#!/usr/bin/env python3
"""
FnLxc — LXC 容器管理后端（完整版 v2）
对标 Unraid LXC Plugin 全部功能：容器管理、快照、备份、克隆、元数据、终端、设置持久化
监听 fnOS 网关代理的 Unix Socket，提供 REST API
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import datetime
import errno
import glob
import json
import logging
import logging.handlers  # RotatingFileHandler
import os
import posixpath
import pty
import re
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import termios
import time
import fcntl
import threading
from urllib.parse import urlsplit

try:
    import host_environment as _hostenv          # 生产：fnlxc_server 在 server/ 目录下直接运行
except ImportError:
    from server import host_environment as _hostenv  # 测试：以 server 包导入

try:
    from aiohttp import web
except ImportError:
    from http.server import HTTPServer, BaseHTTPRequestHandler
    from wsgiref.simple_server import make_server, WSGIServer
    from socketserver import ThreadingMixIn
    HAS_AIOHTTP = False
    import socket as _socket
else:
    HAS_AIOHTTP = True

# ── 日志配置（支持轮转，防止无限膨胀）────────────────────
LOG_FILE = os.path.join(os.environ.get("TRIM_PKGVAR") or "/var/log/apps", "lxcmanager-backend.log")
LOG_MAX_BYTES = 10 * 1024 * 1024   # 单文件最大 10MB
LOG_BACKUP_COUNT = 5               # 保留 5 个轮转备份

# 不再用 basicConfig，避免 root logger 重复输出
_logger = logging.getLogger("fnlxc")
_logger.setLevel(logging.INFO)
_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

# 添加 handler 前先检查，防止重复（模块热重载场景）
if not _logger.handlers:
    # 带轮转的日志文件（/var/log/apps/fnlxc.log）
    _file_log_ok = False
    try:
        _fh = logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT
        )
        _fh.setFormatter(_formatter)
        _logger.addHandler(_fh)
        _file_log_ok = True
    except Exception:
        pass  # 日志目录不存在则跳过，不崩溃

    # 终端输出（cmd/main 把 stderr 追加到 ${TRIM_PKGVAR}/fnlxc.log，该文件不会轮转）
    # 轮转文件可用时只把 WARNING 以上送到 stderr，避免 INFO 级日志把它无限撑大
    _ch = logging.StreamHandler()
    _ch.setFormatter(_formatter)
    if _file_log_ok:
        _ch.setLevel(logging.WARNING)
    _logger.addHandler(_ch)

logger = _logger

# Ensure HOME is set (LXC needs it for .local/share)
if "HOME" not in os.environ or not os.environ.get("HOME"):
    os.environ["HOME"] = "/vol1/1000/lxc"
logger.info("HOME=%s", os.environ.get("HOME", "NOT SET"))

# --- Paths ---
APP_ROOT = os.path.normpath(os.environ.get("TRIM_APPDEST", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")))
UI_DIR = os.path.join(APP_ROOT, "ui")

# 版本号：build.sh 把 manifest 的 version 写进 app/.version，优先读它；常量只是兜底
APP_VERSION_FALLBACK = "2.8.0"


def _read_app_version():
    for _p in (os.path.join(APP_ROOT, ".version"),
               os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".version"))):
        try:
            with open(_p) as _f:
                _v = _f.read().strip()
            if _v:
                return _v
        except Exception:
            continue
    return APP_VERSION_FALLBACK


APP_VERSION = _read_app_version()
GATEWAY_PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/lxcmanager")
SOCKET_PATH = os.environ.get("TRIM_SERVICE_SOCKET", "/var/apps/lxcmanager/lxcmanager.sock")
# 配置路径：TRIM_PKGETC 已包含应用目录（如 /usr/local/apps/@appconf/fnlxc）
# 直接在其下找 fnlxc.cfg；若无此环境变量则用 APP_ROOT/config（开发环境兼容）
_CFG_DIR = os.environ.get("TRIM_PKGETC", "")
if _CFG_DIR:
    SETTINGS_FILE = os.path.join(_CFG_DIR, "fnlxc.cfg")
else:
    _cfg_base = os.path.join(APP_ROOT, "config")
    SETTINGS_FILE = os.path.join(_cfg_base, "fnlxc.cfg")
try:
    os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
except Exception as _e:
    # 目录无权限时不要在导入期崩溃；save_settings 时会再试一次并返回明确错误
    logger.warning("创建配置目录失败 %s: %s", os.path.dirname(SETTINGS_FILE), _e)


def _is_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


# 手动 fpk 升级 = 卸载 + 安装，@appconf 会被重建：配置缺失时从应用目录外的镜像恢复
# （install_callback 也会做同样的事；这里兜底 install_callback 没被调用的情况）。
# 只在作为服务启动时执行，且必须早于下面按配置读取 LXC_PATH；已存在的配置绝不覆盖。
if __name__ == "__main__":
    try:
        _restored, _restore_msg = _hostenv.restore_settings(SETTINGS_FILE)
        if _restore_msg:
            (logger.info if _restored else logger.warning)(_restore_msg)
    except Exception as _e:
        logger.warning("从设置镜像恢复失败: %s", _e)
# 默认 LXC 容器路径（会被 settings 文件覆盖）
LXC_PATH = "/vol1/1000/lxc"
# 启动时从配置读取 LXC_PATH 和存储卷名（覆盖默认值）
_CFG_POOL = None
if os.path.isfile(SETTINGS_FILE):
    with open(SETTINGS_FILE) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line.startswith("lxc_path="):
                _val = _line.split("=", 1)[1].strip()
                if _val:
                    LXC_PATH = _val
            elif _line.startswith("zfs_pool="):
                _CFG_POOL = _line.split("=", 1)[1].strip()
logger.info("LXC_PATH=%s", LXC_PATH)
logger.info("配置指定存储卷=%s", _CFG_POOL)

# ── Storage Backend (btrfs subvolume, LXC dir backend) ─────────────────────
# 本版本不依赖 ZFS。容器存储改为「LXC dir 后端 + btrfs 子卷」：
#   容器目录      {LXC_PATH}/{name}/
#   rootfs 子卷   {LXC_PATH}/{name}/rootfs            → lxc.rootfs.path = dir:<path>
#   快照子卷      {LXC_PATH}/{name}/.snapshots/{snap} （只读子卷）
#   备份          btrfs send → xz ；恢复 xz -dc → btrfs receive
# 非 btrfs 卷上容器仍可创建/启动（纯目录），但快照/克隆/备份会返回明确错误。
ZFS_POOL = None            # 兼容字段：存储卷名（如 vol1）；非 btrfs 为空串
ZFS_BASE_DATASET = "lxc"   # 兼容字段：命名空间，固定 lxc
STORAGE_IS_BTRFS = False
BTRFS_BIN = "/bin/btrfs"

SNAP_DIRNAME = ".snapshots"


def btrfs_run(args, timeout=120):
    """执行 btrfs 命令，返回 (rc, stdout, stderr)"""
    try:
        r = subprocess.run([BTRFS_BIN] + args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", "btrfs 命令不存在"
    except subprocess.TimeoutExpired:
        return 124, "", "btrfs 命令超时"
    except Exception as e:
        return 1, "", str(e)


def zfs_run(args, timeout=30, check=True):
    """兼容旧调用：参数按 btrfs 子命令解释"""
    rc, out, err = btrfs_run(args, timeout=timeout)
    return rc, out, err


def fs_type_of(path):
    """返回路径所在文件系统类型（btrfs / ext4 / ...）"""
    try:
        r = subprocess.run(["stat", "-f", "-c", "%T", path], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _volume_name(path):
    parts = os.path.abspath(path).strip("/").split("/")
    return parts[0] if parts else ""


def subvol_is(path):
    """判断路径是否为 btrfs 子卷"""
    if not os.path.isdir(path):
        return False
    rc, _, _ = btrfs_run(["subvolume", "show", path], timeout=30)
    return rc == 0


def _btrfs_fs_root(path):
    """返回 path 所在 btrfs 文件系统的挂载根（btrfs subvolume list 的相对路径以它为基准）"""
    best = ""
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.rstrip("\n").split(" - ")
                if len(parts) != 2:
                    continue
                fstype = parts[1].split(" ")[0] if parts[1].split(" ") else ""
                if fstype != "btrfs":
                    continue
                mp = parts[0].split(" ")[4].replace("\\040", " ")
                if path == mp or path.startswith(mp.rstrip("/") + "/"):
                    if len(mp) > len(best):
                        best = mp
    except Exception:
        best = ""
    if best:
        return best
    return "/" + _volume_name(path)


def _subvol_nested(path):
    """列出 path 内部所有的嵌套子卷（绝对路径，深的在前；不含 path 自身）"""
    fs_root = _btrfs_fs_root(path)
    rc, out, _ = btrfs_run(["subvolume", "list", fs_root], timeout=120)
    if rc != 0:
        return []
    prefix = os.path.abspath(path).rstrip("/") + "/"
    nested = []
    for line in out.splitlines():
        if " path " not in line:
            continue
        rel = line.split(" path ", 1)[1]
        ap = os.path.join(fs_root, rel)
        if ap.startswith(prefix):
            nested.append(ap)
    # 深的先删，避免父卷先删时子卷仍在
    nested.sort(key=lambda x: x.count("/"), reverse=True)
    return nested


def subvol_delete_recursive(path, timeout=900):
    """删除 btrfs 子卷，先清掉它内部的嵌套子卷。

    btrfs 不允许删除仍含嵌套子卷的子卷（会报 "Directory not empty"）。
    容器里跑过 Docker（默认 btrfs 存储驱动 / Podman 等）时，rootfs 里会
    长出 .../var/lib/docker/btrfs/subvolumes/<hash> 这类嵌套子卷，此时
    回滚快照、删除容器都会失败。这里由深到浅清一遍，再删目标子卷。
    """
    if not subvol_is(path):
        return True
    nested = _subvol_nested(path)
    if nested:
        logger.info("子卷 %s 内有 %d 个嵌套子卷，先清理", path, len(nested))
    for child in nested:
        rc, _, err = btrfs_run(["subvolume", "delete", child], timeout=timeout)
        if rc != 0:
            logger.warning("删除嵌套子卷失败 %s: %s", child, err.strip()[:300])
    rc, _, err = btrfs_run(["subvolume", "delete", path], timeout=timeout)
    if rc != 0:
        logger.error("删除子卷失败 %s: %s", path, err.strip()[:300])
        return False
    return True


def _validate_zfs_pool_name(pool):
    """校验卷名是否合法（保留旧接口名）"""
    return isinstance(pool, str) and bool(re.fullmatch(r'[a-zA-Z][a-zA-Z0-9._-]*', pool))


def _container_name_of(dataset):
    """把各种 dataset 写法归一成容器名

    支持：lxc/foo、vol1/lxc/foo、/vol1/lxc/foo/rootfs、foo
    """
    p = str(dataset or "").strip()
    if not p:
        return ""
    if p.startswith("/"):
        p = p.rstrip("/")
        if p.endswith("/rootfs"):
            p = os.path.dirname(p)
        return os.path.basename(p)
    parts = [x for x in p.split("/") if x]
    if "lxc" in parts:
        parts = parts[parts.index("lxc") + 1:]
    return parts[-1] if parts else ""


def ds_rootfs(dataset):
    """dataset → rootfs 子卷绝对路径"""
    return os.path.join(LXC_PATH, _container_name_of(dataset), "rootfs")


def ds_snapdir(dataset):
    """dataset → 快照目录绝对路径"""
    return os.path.join(LXC_PATH, _container_name_of(dataset), SNAP_DIRNAME)


def snap_path(dataset, snap):
    return os.path.join(ds_snapdir(dataset), snap)


def _valid_name(name):
    return validate_container_name(name)


def _valid_snap(snap):
    return isinstance(snap, str) and bool(re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", snap)) and ".." not in snap and snap not in (".", "..")


def detect_zfs_pool(preferred_pool=None):
    """兼容旧调用名：探测存储卷并刷新全局状态。

    - LXC_PATH 落在 btrfs 上 → STORAGE_IS_BTRFS=True，ZFS_POOL=卷名，并把 LXC_PATH 建成子卷
    - 否则 → STORAGE_IS_BTRFS=False，ZFS_POOL=""，容器仍可用（dir 后端，无 CoW 功能）
    """
    global ZFS_POOL, ZFS_BASE_DATASET, STORAGE_IS_BTRFS, LXC_PATH
    ZFS_BASE_DATASET = "lxc"

    # 父目录必须存在才能判断文件系统类型
    _parent = os.path.dirname(os.path.abspath(LXC_PATH)) or "/"
    try:
        os.makedirs(_parent, exist_ok=True)
    except Exception as e:
        logger.warning("创建 LXC_PATH 父目录失败: %s", e)

    fs = fs_type_of(_parent)
    STORAGE_IS_BTRFS = (fs == "btrfs")
    if STORAGE_IS_BTRFS:
        ZFS_POOL = preferred_pool or _volume_name(LXC_PATH)
        if not os.path.exists(LXC_PATH):
            rc, _, err = btrfs_run(["subvolume", "create", LXC_PATH], timeout=60)
            if rc != 0:
                logger.info("LXC_PATH 子卷创建失败（改用普通目录）: %s", err.strip()[:200])
                try:
                    os.makedirs(LXC_PATH, exist_ok=True)
                except Exception as e:
                    logger.warning("创建 LXC_PATH 失败: %s", e)
        elif not subvol_is(LXC_PATH):
            logger.info("LXC_PATH 已存在且非子卷（沿用普通目录）: %s", LXC_PATH)
        logger.info("存储后端: btrfs 子卷（卷=%s，LXC_PATH=%s）", ZFS_POOL, LXC_PATH)
        return ZFS_POOL

    ZFS_POOL = ""
    logger.warning(
        "存储后端: %s（非 btrfs）——容器可创建/运行，但快照/克隆/备份不可用。LXC_PATH=%s",
        fs or "unknown", LXC_PATH)
    return None


# ── 兼容层：旧 zfs_* 接口 → btrfs 子卷实现 ────────────────────────────────

def zfs_dataset_exists(dataset):
    """rootfs 子卷（或目录）是否存在"""
    return os.path.isdir(ds_rootfs(dataset))


def zfs_create_dataset(dataset, pool=None):
    """创建容器 rootfs 子卷；btrfs 上用子卷，其他文件系统退化为普通目录

    Returns: (ok, rootfs_absolute_path)
    """
    name = _container_name_of(dataset)
    rootfs = ds_rootfs(dataset)
    if not _valid_name(name):
        logger.error("zfs_create_dataset 拒绝非法容器名: %s", dataset)
        return False, rootfs
    try:
        os.makedirs(os.path.join(LXC_PATH, name), exist_ok=True)
    except Exception as e:
        logger.warning("创建容器目录失败 %s: %s", name, e)
        return False, rootfs
    if os.path.isdir(rootfs):
        return True, rootfs
    if STORAGE_IS_BTRFS:
        rc, _, err = btrfs_run(["subvolume", "create", rootfs], timeout=120)
        if rc != 0:
            logger.warning("btrfs 子卷创建失败 %s: %s", rootfs, err.strip()[:300])
            return False, rootfs
    else:
        try:
            os.makedirs(rootfs, exist_ok=True)
        except Exception as e:
            logger.warning("创建 rootfs 目录失败 %s: %s", rootfs, e)
            return False, rootfs
    return True, rootfs


def zfs_snapshot_exists(dataset, snap):
    """快照子卷是否存在"""
    if not _valid_snap(snap):
        return False
    return os.path.isdir(snap_path(dataset, snap))


def find_snapshot_dataset(pool, snap_name):
    """按快照名反查所属容器（源容器已删除但快照残留的场景）

    Returns: (rootfs_path, snap_full) or (None, None)
    """
    if not _valid_snap(snap_name):
        return None, None
    try:
        for entry in os.listdir(LXC_PATH):
            sp = os.path.join(LXC_PATH, entry, SNAP_DIRNAME, snap_name)
            if os.path.isdir(sp):
                return ds_rootfs(entry), f"{ds_rootfs(entry)}@{snap_name}"
    except Exception:
        pass
    return None, None


def zfs_create_snapshot(dataset, snap_name, pool=None):
    """创建只读快照子卷

    Returns: (ok, snap_full) —— snap_full 形如 "<rootfs路径>@<snap>"
    """
    if not _valid_snap(snap_name):
        logger.error("zfs_create_snapshot 拒绝非法快照名: %s", snap_name)
        return False, ""
    rootfs = ds_rootfs(dataset)
    snapdir = ds_snapdir(dataset)
    sp = os.path.join(snapdir, snap_name)
    snap_full = f"{rootfs}@{snap_name}"
    if not os.path.isdir(rootfs):
        logger.error("rootfs 不存在，无法快照: %s", rootfs)
        return False, snap_full
    if not STORAGE_IS_BTRFS:
        logger.error("当前存储不是 btrfs，无法创建快照: %s", rootfs)
        return False, snap_full
    if os.path.isdir(sp):
        logger.info("快照已存在: %s", sp)
        return True, snap_full
    os.makedirs(snapdir, exist_ok=True)
    rc, _, err = btrfs_run(["subvolume", "snapshot", "-r", rootfs, sp], timeout=300)
    if rc != 0:
        logger.error("btrfs 快照失败 %s: %s", sp, err.strip()[:300])
        return False, snap_full
    return True, snap_full


def _du_bytes(path):
    try:
        r = subprocess.run(["du", "-sb", path], capture_output=True, text=True, timeout=20)
        if r.returncode == 0 and r.stdout:
            return r.stdout.split()[0]
    except Exception:
        pass
    return "0"


def zfs_list_snapshots(dataset, pool=None):
    """列出容器快照，返回 [{name, dataset, snap_full, used, refer, created_ts}]"""
    snapdir = ds_snapdir(dataset)
    if not os.path.isdir(snapdir):
        return []
    snaps = []
    for entry in sorted(os.listdir(snapdir)):
        sp = os.path.join(snapdir, entry)
        if not os.path.isdir(sp):
            continue
        try:
            ts = str(int(os.stat(sp).st_mtime))
        except Exception:
            ts = "0"
        size = _du_bytes(sp)
        snaps.append({
            "name": entry,
            "dataset": ds_rootfs(dataset),
            "snap_full": f"{ds_rootfs(dataset)}@{entry}",
            "used": size,
            "refer": size,
            "created_ts": ts,
        })
    return snaps


def zfs_delete_snapshot(dataset, snap_name, pool=None):
    """删除快照子卷"""
    if not _valid_snap(snap_name):
        logger.error("zfs_delete_snapshot 拒绝非法快照名: %s", snap_name)
        return False
    sp = snap_path(dataset, snap_name)
    if not os.path.isdir(sp):
        return True
    if subvol_is(sp):
        rc, _, err = btrfs_run(["subvolume", "delete", sp], timeout=300)
        if rc != 0:
            logger.warning("btrfs 删除快照失败 %s: %s", sp, err.strip()[:300])
            return False
        return True
    shutil.rmtree(sp, ignore_errors=True)
    return True


def zfs_rollback(dataset, snap_name, pool=None):
    """把 rootfs 恢复到快照内容（快照本身保留，可重复恢复）

    等价于 zfs rollback：容器须先 stop。
    """
    if not _valid_snap(snap_name):
        logger.error("zfs_rollback 拒绝非法快照名: %s", snap_name)
        return False
    rootfs = ds_rootfs(dataset)
    sp = snap_path(dataset, snap_name)
    if not os.path.isdir(sp):
        logger.error("快照不存在: %s", sp)
        return False
    if not STORAGE_IS_BTRFS:
        logger.error("当前存储不是 btrfs，无法回滚")
        return False
    # 先删除当前 rootfs（子卷或目录），再从快照生成可写子卷
    # 用递归删除：rootfs 里可能有嵌套子卷（如容器内 Docker 的 btrfs 存储驱动），
    # 直接 btrfs subvolume delete 会报 "Directory not empty"
    if subvol_is(rootfs):
        if not subvol_delete_recursive(rootfs):
            logger.error("回滚前删除 rootfs 子卷失败: %s", rootfs)
            return False
    elif os.path.isdir(rootfs):
        shutil.rmtree(rootfs, ignore_errors=True)
    rc, _, err = btrfs_run(["subvolume", "snapshot", sp, rootfs], timeout=900)
    if rc != 0:
        logger.error("回滚生成 rootfs 失败 %s: %s", rootfs, err.strip()[:300])
        return False
    return True


def zfs_clone(snap_full, new_dataset, pool=None):
    """从快照克隆出新容器的 rootfs 子卷

    Returns: (ok, new_rootfs_path)
    """
    new_rootfs = ds_rootfs(new_dataset)
    name = _container_name_of(new_dataset)
    if not _valid_name(name):
        logger.error("zfs_clone 拒绝非法容器名: %s", new_dataset)
        return False, new_rootfs
    if "@" not in str(snap_full):
        logger.error("zfs_clone 拒绝非法 snap_full: %s", snap_full)
        return False, new_rootfs
    ds_part, snap = str(snap_full).split("@", 1)
    if not _valid_snap(snap):
        logger.error("zfs_clone 拒绝非法快照名: %s", snap)
        return False, new_rootfs
    sp = snap_path(ds_part, snap)
    if not os.path.isdir(sp):
        logger.error("zfs_clone 源快照不存在: %s", sp)
        return False, new_rootfs
    if not STORAGE_IS_BTRFS:
        logger.error("当前存储不是 btrfs，无法克隆")
        return False, new_rootfs
    try:
        os.makedirs(os.path.dirname(new_rootfs), exist_ok=True)
    except Exception as e:
        logger.warning("创建克隆目标目录失败: %s", e)
        return False, new_rootfs
    if os.path.isdir(new_rootfs):
        return True, new_rootfs
    rc, _, err = btrfs_run(["subvolume", "snapshot", sp, new_rootfs], timeout=900)
    if rc != 0:
        logger.error("btrfs 克隆失败 %s: %s", new_rootfs, err.strip()[:300])
        return False, new_rootfs
    return True, new_rootfs


def zfs_destroy_dataset(dataset, pool=None, recursive=False):
    """销毁容器的全部子卷（快照 → rootfs → 目录）"""
    name = _container_name_of(dataset)
    if not _valid_name(name):
        logger.error("zfs_destroy_dataset 拒绝非法容器名: %s", dataset)
        return False
    cdir = os.path.join(LXC_PATH, name)
    if not os.path.isdir(cdir):
        return True
    snapdir = ds_snapdir(dataset)
    if os.path.isdir(snapdir):
        for entry in list(os.listdir(snapdir)):
            sp = os.path.join(snapdir, entry)
            if subvol_is(sp):
                btrfs_run(["subvolume", "delete", sp], timeout=300)
    rootfs = ds_rootfs(dataset)
    if subvol_is(rootfs):
        if not subvol_delete_recursive(rootfs):
            logger.error("rootfs 子卷删除失败，保留容器目录 %s", cdir)
            return False
    shutil.rmtree(cdir, ignore_errors=True)
    return True


def zfs_unmount_dataset(dataset, pool=None, force=True):
    """dir 后端无需卸载，保留空实现"""
    return True


def _stop_containers_under_path(lxc_path, timeout=30):
    """停止指定路径下所有运行中的容器（同步版，供 executor 调用）"""
    if not lxc_path or not os.path.isdir(lxc_path):
        return
    r = run_lxc("ls", ["--fancy"], timeout=15)
    if r["code"] != 0:
        if r["code"] < 0:
            logger.warning("lxc-ls 列出容器失败: %s", r["stderr"])
        return
    for line in r["stdout"].strip().split("\n")[1:]:
        if not line.strip():
            continue
        parts = line.split(None, 7)
        if len(parts) < 2:
            continue
        name, state = parts[0], parts[1].lower()
        if state == "running":
            logger.info("停止运行中的容器: %s", name)
            run_lxc("stop", ["-n", name, "-t", str(timeout)], timeout=timeout + 5)


def cleanup_old_pool_datasets(old_pool, old_lxc_path=None):
    """切换存储卷后的清理：btrfs 模式下不做破坏性删除，仅记录

    旧数据仍留在旧卷上，由用户自行确认后手动删除，避免误删。
    """
    if old_pool:
        logger.info("存储卷已切换（旧卷=%s，旧路径=%s）；本版本不自动删除旧数据",
                    old_pool, old_lxc_path or "?")


def send_snapshot_argv(dataset, snap_name):
    """返回 btrfs send 的 argv（备份用）"""
    return [BTRFS_BIN, "send", snap_path(dataset, snap_name)]


def rootfs_used_bytes(dataset):
    """rootfs 实际占用字节数（备份进度估算用）"""
    try:
        return int(_du_bytes(ds_rootfs(dataset)))
    except Exception:
        return 0


def _human_size(nbytes):
    try:
        v = float(nbytes)
    except Exception:
        return "0"
    for unit in ("B", "K", "M", "G", "T", "P"):
        if v < 1024 or unit == "P":
            return f"{int(v)}B" if unit == "B" else f"{v:.1f}{unit}"
        v /= 1024
    return f"{v:.1f}P"


def list_storage_volumes():
    """列出可用 btrfs 存储卷（name/mountpoint/size/free/health）

    供 /api/zfs/pools 使用；返回结构保持旧 ZFS 版字段，前端无需改动。
    """
    vols = []
    try:
        seen = set()
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3 or parts[2] != "btrfs":
                    continue
                mp = parts[1].replace("\\040", " ")
                if mp in seen:
                    continue
                seen.add(mp)
                try:
                    st = os.statvfs(mp)
                    total = st.f_blocks * st.f_frsize
                    free = st.f_bavail * st.f_frsize
                except Exception:
                    continue
                name = _volume_name(mp) or mp.strip("/").replace("/", "_") or "btrfs"
                if any(x in name for x in ("boot", "data")):
                    continue
                vols.append({
                    "name": name,
                    "size": _human_size(total),
                    "free": _human_size(free),
                    "health": "btrfs",
                    "mountpoint": mp,
                })
        vols.sort(key=lambda v: v["mountpoint"])
        # 同一卷可能被多次挂载（bind mount / 子挂载），按卷名去重保留最浅挂载点
        _uniq = {}
        for v in vols:
            if v["name"] not in _uniq:
                _uniq[v["name"]] = v
        vols = list(_uniq.values())
    except Exception as e:
        logger.warning("获取存储卷列表异常: %s", e)
    return vols


def zfs_send(dataset, snap_name, output_path, pool=None):
    """btrfs send 快照流到文件"""
    if not os.path.isdir(snap_path(dataset, snap_name)):
        logger.error("zfs_send 快照不存在: %s", snap_path(dataset, snap_name))
        return False
    try:
        with open(output_path, "wb") as out:
            p = subprocess.Popen(send_snapshot_argv(dataset, snap_name),
                                 stdout=out, stderr=subprocess.PIPE)
            _, err_bytes = p.communicate(timeout=1800)
        if p.returncode != 0:
            logger.error("btrfs send 失败: %s", err_bytes.decode(errors="replace")[:300])
            return False
        return True
    except Exception as e:
        logger.error("btrfs send 异常: %s", e)
        return False


def zfs_recv(new_dataset, input_path, pool=None):
    """btrfs receive 从备份流恢复出 rootfs 子卷"""
    name = _container_name_of(new_dataset)
    if not _valid_name(name):
        logger.error("zfs_recv 拒绝非法容器名: %s", new_dataset)
        return False
    if not STORAGE_IS_BTRFS:
        logger.error("当前存储不是 btrfs，无法用 btrfs receive 恢复")
        return False
    rootfs = ds_rootfs(new_dataset)
    parent = os.path.dirname(rootfs)
    staging = os.path.join(parent, ".restore_tmp")
    try:
        os.makedirs(parent, exist_ok=True)
        shutil.rmtree(staging, ignore_errors=True)
        os.makedirs(staging, exist_ok=True)
        with open(input_path, "rb") as fin:
            p = subprocess.run([BTRFS_BIN, "receive", staging], stdin=fin,
                               capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            logger.error("btrfs receive 失败: %s", (p.stderr or "")[:300])
            shutil.rmtree(staging, ignore_errors=True)
            return False
        entries = [e for e in os.listdir(staging)]
        if len(entries) != 1:
            logger.error("btrfs receive 产出异常（%d 个条目）", len(entries))
            shutil.rmtree(staging, ignore_errors=True)
            return False
        src = os.path.join(staging, entries[0])
        if os.path.isdir(rootfs):
            if subvol_is(rootfs):
                btrfs_run(["subvolume", "delete", rootfs], timeout=900)
            else:
                shutil.rmtree(rootfs, ignore_errors=True)
        os.rename(src, rootfs)
        shutil.rmtree(staging, ignore_errors=True)
        return True
    except Exception as e:
        logger.error("btrfs receive 异常: %s", e)
        shutil.rmtree(staging, ignore_errors=True)
        return False


def zfs_get_dataset_from_path(rootfs_path):
    """从 lxc.rootfs.path 值里取出路径/数据集（去掉 backend 前缀）"""
    for prefix in ("zfs:", "btrfs:", "dir:"):
        if rootfs_path.startswith(prefix):
            return rootfs_path[len(prefix):]
    return None


def container_is_zfs(name):
    """容器是否使用可快照的存储后端（dir/btrfs/zfs 前缀均视为本应用托管）"""
    config_path = os.path.join(LXC_PATH, name, "config")
    if not os.path.isfile(config_path):
        return False
    try:
        with open(config_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("lxc.rootfs.path"):
                    val = line.split("=", 1)[1].strip() if "=" in line else ""
                    return val.startswith(("dir:", "btrfs:", "zfs:"))
    except Exception:
        pass
    return False


def zfs_container_dataset(name):
    """获取容器 rootfs 路径（绝对路径）"""
    config_path = os.path.join(LXC_PATH, name, "config")
    if not os.path.isfile(config_path):
        return None
    try:
        with open(config_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("lxc.rootfs.path"):
                    if "=" not in line:
                        continue
                    val = line.split("=", 1)[1].strip()
                    for prefix in ("zfs:", "btrfs:", "dir:"):
                        if val.startswith(prefix):
                            return val[len(prefix):]
    except Exception:
        pass
    default = os.path.join(LXC_PATH, name, "rootfs")
    return default if os.path.isdir(default) else None

# 任务进度文件（参考 PVE：进度写入临时 JSON 文件，前端轮询读取）
# 文件路径: DATA_DIR/task_{mode}_{key}.json
# - backup:  mode="backup",  key=container_name
# - restore: mode="restore", key=container_name (新容器名，从备份恢复时)
# - create:  mode="create",  key=container_name (新容器名，从备份创建时)
# 路径：优先 TRIM_PKGVAR（@appdata），fallback 到 /tmp
_DATA_DIR = os.environ.get("TRIM_PKGVAR", "")
if _DATA_DIR:
    _DATA_DIR = os.path.join(_DATA_DIR, "tasks")
else:
    _DATA_DIR = "/tmp/lxcmanager_tasks"

def _task_path(mode, key):
    safe = re.sub(r'[^a-zA-Z0-9_.-]', '_', key)
    safe = safe.replace('..', '_')  # 防止 .. 穿越
    return os.path.join(_DATA_DIR, f"task_{mode}_{safe}.json")

def _load_task(mode, key):
    """从文件加载任务状态，找不到返回 None"""
    p = _task_path(mode, key)
    if os.path.isfile(p):
        try:
            with open(p) as f:
                return json.loads(f.read())
        except Exception:
            return None
    return None

def _save_task(mode, key, data):
    """原子写入任务状态到文件（排除不可序列化字段）"""
    try:
        os.makedirs(_DATA_DIR, exist_ok=True)
        path = _task_path(mode, key)
        tmp = path + f".{threading.get_ident()}.tmp"
        # 过滤掉不可序列化的字段（proc、Popen 对象等）
        clean = {k: v for k, v in data.items() if k != "proc" and not callable(v)}
        with open(tmp, "w") as f:
            json.dump(clean, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        logger.error("任务文件写入失败 [%s/%s]: %s", mode, key, e)

def _delete_task(mode, key):
    """删除任务文件（完成后清理）"""
    try:
        os.unlink(_task_path(mode, key))
    except Exception:
        pass


# 在容器列表里展示的任务：恢复已有容器 / 从备份创建新容器
CONTAINER_TASK_MODES = ("restore", "create")
_CONTAINER_TASK_FILE_RE = re.compile(r"^task_(restore|create)_(.+)\.json$")


def _task_started_at(mode, key):
    """任务开始时间：沿用任务文件里已有的 started_at，没有则取当前时间"""
    task = _load_task(mode, key)
    if isinstance(task, dict) and isinstance(task.get("started_at"), (int, float)) and task["started_at"] > 0:
        return int(task["started_at"])
    return int(time.time())


def list_container_tasks():
    """{容器名: task}：restore/create 中 status 为 running/error 的任务（同名时 running 优先）。
    done 任务不列出（30 分钟后自动删除）；error 任务保留到用户清除。"""
    tasks = {}
    try:
        files = os.listdir(_DATA_DIR)
    except OSError:
        return tasks
    for fn in files:
        m = _CONTAINER_TASK_FILE_RE.match(fn)
        if not m or not validate_container_name(m.group(2)):
            continue
        mode, name = m.groups()
        task = _load_task(mode, name)
        if not isinstance(task, dict) or task.get("status") not in ("running", "error"):
            continue
        started = task.get("started_at")
        if not isinstance(started, (int, float)) or started <= 0:
            try:
                started = int(os.path.getmtime(_task_path(mode, name)))
            except OSError:
                started = 0
        pct = task.get("pct", -1)
        entry = {"mode": mode, "status": task["status"], "msg": str(task.get("msg") or ""),
                 "pct": pct if isinstance(pct, (int, float)) else -1, "started_at": int(started)}
        prev = tasks.get(name)
        if prev is None or (prev["status"] != "running" and entry["status"] == "running"):
            tasks[name] = entry
    return tasks


def clear_container_task(name):
    """删除容器的 error 状态恢复/创建任务文件。返回 (ok, http_status, msg)；有进行中的任务时拒绝。"""
    found = []
    for mode in CONTAINER_TASK_MODES:
        task = _load_task(mode, name)
        if not isinstance(task, dict):
            continue
        if task.get("status") == "running":
            return False, 409, "任务仍在进行中，无法清除"
        if task.get("status") == "error":
            found.append(mode)
    if not found:
        return False, 404, "没有可清除的失败任务"
    for mode in found:
        _delete_task(mode, name)
    logger.info("已清除容器 %s 的失败任务: %s", name, ", ".join(found))
    return True, 200, "已清除"


def mark_interrupted_container_tasks():
    """服务启动时：上次进程里还在 running 的恢复/创建任务已随进程中断，改为 error，避免页面一直显示“恢复中”。"""
    changed = []
    for name, task in list_container_tasks().items():
        if task["status"] != "running":
            continue
        _save_task(task["mode"], name, {"status": "error", "pct": 0, "started_at": task["started_at"],
                                        "msg": "服务重启，任务已中断（请检查容器目录与 .bak-* / .restore-* 残留）"})
        changed.append(name)
    if changed:
        logger.warning("服务重启前未完成的恢复/创建任务已标记为失败: %s", ", ".join(changed))
    return changed


def merge_container_tasks(summaries, tasks=None):
    """把恢复/创建任务合并进容器列表：已存在的容器加 task 字段；还不存在的插入占位条目。"""
    if tasks is None:
        tasks = list_container_tasks()
    rows = list(summaries)
    listed = set()
    for c in rows:
        task = tasks.get(c.get("name"))
        if task:
            c["task"] = task
        listed.add(c.get("name"))
    for name, task in tasks.items():
        if name in listed:
            continue
        info = empty_container_info(name)
        info["state"] = "restoring" if task["status"] == "running" else "restore_failed"
        info.pop("ip", None)
        info.update(ips=[], description="", webui_url="", container_order=0,
                    task=task, placeholder=True)
        rows.append(info)
    return sort_container_summaries(rows)


# ── Backup progress tracking ──
# NOTE: backup_tasks 保留用于内存引用，_run_zfs_backup 同时写文件供轮询
backup_tasks = {}
backup_tasks_lock = threading.Lock()

def start_backup_task(name):
    """在后台线程中执行容器备份（btrfs send | xz）。实时更新进度到 backup_tasks[name]"""
    def _fail(task, msg):
        # 进度接口优先读任务文件，只改内存不落盘的话前端会永远看到 running
        with backup_tasks_lock:
            task["status"] = "error"
            task["error"] = msg
        _save_task("backup", name, task)

    def _run():
        with backup_tasks_lock:
            task = backup_tasks.get(name)
        if not task:
            return
        try:
            settings = load_settings()
            backup_root = settings.get("backup_path", "/vol1/1000/lxc/bak")
            backup_dir = os.path.join(backup_root, name)
            os.makedirs(backup_dir, exist_ok=True)
            # 写入目标的父目录同样校验：<备份路径>/<容器名> 若是指向别处的符号链接则拒绝
            if os.path.islink(backup_dir) or not _is_within(os.path.realpath(backup_dir), os.path.realpath(backup_root)):
                _fail(task, f"备份目录 {backup_dir} 是符号链接或越出备份路径，已拒绝写入")
                return
        except Exception as e:
            _fail(task, f"创建备份目录失败: {e}")
            return
        if not container_is_zfs(name):
            _fail(task, "只有 btrfs 子卷容器支持备份（当前容器为 dir 目录）")
            return

        dataset = zfs_container_dataset(name)
        if not dataset:
            _fail(task, f"无法获取容器 {name} 的 rootfs 路径")
            return

        _run_zfs_backup(name, dataset, backup_dir, task)

    with backup_tasks_lock:
        prev = backup_tasks.get(name)
        if prev and prev["status"] in ("done", "error"):
            del backup_tasks[name]
        backup_tasks[name] = {
            "status": "running",
            "current_size": 0,
            "total_size": 0,
            "rootfs_size": 0,
            "elapsed": 0,
            "start_time": time.time(),
            "output_file": "",
            "proc": None,
        }
        # 同时写文件供前端轮询
        _save_task("backup", name, backup_tasks[name])
    t = threading.Thread(target=_run, daemon=True)
    t.start()


def _run_zfs_backup(name, dataset, backup_dir, task):
    """容器备份：打临时只读快照 → btrfs send | xz → 删临时快照"""
    with backup_tasks_lock:
        task["total_size"] = 0
        task["rootfs_size"] = 0

    snap_ts = time.strftime("%H.%M.%S_%Y-%m-%d")
    tmp_snap = f"_bak_{snap_ts}"
    snap_full = f"{dataset}@{tmp_snap}"
    timestamp = time.strftime("%H.%M.%S_%Y-%m-%d")
    output_file = os.path.join(backup_dir, f"{timestamp}_{name}.zfs.xz")
    ncores = os.cpu_count() or 2
    threads = max(1, ncores // 2)

    was_running = False
    try:
        # 1. 估算总大小（rootfs 实际占用）
        try:
            total_sz = rootfs_used_bytes(dataset)
            if total_sz > 0:
                # xz 压缩率约 30%
                with backup_tasks_lock:
                    task["total_size"] = int(total_sz * 0.30)
                _save_task("backup", name, task)
        except Exception:
            pass

        # 2. 检查是否在运行
        try:
            info_r = run_lxc("info", ["-n", name, "-s"], timeout=10)
            if "running" in info_r["stdout"].lower():
                was_running = True
                logger.info("容器 %s 正在运行，停止中...", name)
                run_lxc("stop", ["-n", name, "-t", "15"], timeout=30)
        except Exception:
            pass

        # 3. 打临时快照
        ok, _ = zfs_create_snapshot(dataset, tmp_snap, ZFS_POOL)
        if not ok:
            raise Exception(f"btrfs 快照创建失败: {dataset}@{tmp_snap}")

        # 4. btrfs send | xz
        try:
            logger.info("btrfs 备份 %s → %s", name, output_file)
            zfs_send_cmd = send_snapshot_argv(dataset, tmp_snap)
            xz_cmd = ["xz", f"-T{threads}", "-6"]

            # stderr 不能用 PIPE：进程存活期间无人读取，btrfs send 刷满 64KB 管道缓冲就会死锁，
            # 备份线程永远卡在 running。改写到临时文件，结束后再读。
            import tempfile
            with open(output_file, "wb") as f, \
                    tempfile.TemporaryFile() as send_err, \
                    tempfile.TemporaryFile() as xz_err:
                send_proc = subprocess.Popen(zfs_send_cmd, stdout=subprocess.PIPE, stderr=send_err)
                xz_proc = subprocess.Popen(xz_cmd, stdin=send_proc.stdout, stdout=f, stderr=xz_err)
                send_proc.stdout.close()

                task["proc"] = xz_proc
                while xz_proc.poll() is None:
                    time.sleep(2)
                    if os.path.isfile(output_file):
                        cur_size = os.path.getsize(output_file)
                        with backup_tasks_lock:
                            task["current_size"] = cur_size
                            task["output_file"] = output_file
                            task["elapsed"] = int(time.time() - task["start_time"])
                        _save_task("backup", name, task)

                xz_proc.wait()
                send_proc.wait()

                def _read_err(fh):
                    try:
                        fh.seek(0)
                        return fh.read().decode(errors="replace").strip()[-500:]
                    except Exception:
                        return ""
                s_err = _read_err(send_err)
                x_err = _read_err(xz_err)

            with backup_tasks_lock:
                task["elapsed"] = int(time.time() - task["start_time"])
                if xz_proc.returncode == 0 and send_proc.returncode == 0:
                    final_size = os.path.getsize(output_file) if os.path.isfile(output_file) else 0
                    task["current_size"] = final_size
                    task["output_file"] = output_file
                    task["status"] = "done"
                    logger.info("btrfs 备份完成: %s (%d bytes)", output_file, final_size)
                    try:
                        removed = rotate_backups(name)
                        if removed:
                            logger.info("Backup rotation: removed %d old backup(s) for %s", removed, name)
                    except Exception as e:
                        logger.warning("Backup rotation failed for %s: %s", name, e)
                else:
                    err_parts = []
                    if send_proc.returncode:
                        err_parts.append(f"btrfs send exit={send_proc.returncode}: {s_err}")
                    if xz_proc.returncode:
                        err_parts.append(f"xz exit={xz_proc.returncode}: {x_err}")
                    task["status"] = "error"
                    task["error"] = "; ".join(err_parts) or "备份失败"
            # 写文件（done/error）并 5 分钟后清理
            _save_task("backup", name, task)
            def _cleanup():
                time.sleep(1800)
                _delete_task("backup", name)
            threading.Thread(target=_cleanup, daemon=True).start()
        finally:
            # 5. 删除临时快照（无论成功失败都清理）
            zfs_delete_snapshot(dataset, tmp_snap, ZFS_POOL)

    except Exception as e:
        with backup_tasks_lock:
            task["status"] = "error"
            task["error"] = str(e)
        _save_task("backup", name, task)
        logger.exception("备份失败: %s", e)
    finally:
        if was_running:
            try:
                run_lxc("start", ["-d", "-n", name], timeout=30)
                logger.info("容器 %s 已重新启动", name)
            except Exception as e:
                logger.warning("重启容器 %s 失败: %s", name, e)


# ── Config file detection ──
_prev_network = {}
_prev_network_lock = threading.Lock()

# ── Default settings ──
DEFAULT_SETTINGS = {
    "default_path": LXC_PATH,
    "zfs_pool": ZFS_POOL or "",
    "default_interface": "",
    "backup_path": "/vol1/1000/lxc/bak",
    "backup_keep": "7",
    "backup_compression": "6",
    "backup_threads": "4",
    "backup_use_snapshot": "false",
    "backup_max_per_container": "5",
    'lxc_path': LXC_PATH,
    "lxc_mirror": "https://mirrors.tuna.tsinghua.edu.cn/lxc-images",
    "stop_timeout": "180",
    "network_type": "lxcbr0",
    "cache_dir": "/vol1/1000/lxc/template",
}

PROXMOX_MIRROR = "https://mirrors.tuna.tsinghua.edu.cn/proxmox/images/system/"
TEMPLATE_CACHE_DIR = "/vol1/1000/lxc/template"

LXC_CMDS = {
    "ls": "/usr/bin/lxc-ls", "info": "/usr/bin/lxc-info",
    "start": "/usr/bin/lxc-start", "stop": "/usr/bin/lxc-stop",
    "freeze": "/usr/bin/lxc-freeze", "unfreeze": "/usr/bin/lxc-unfreeze",
    "restart": "/usr/bin/lxc-stop", "destroy": "/usr/bin/lxc-destroy",
    "snapshot": "/usr/bin/lxc-snapshot", "config": "/usr/bin/lxc-config",
    "copy": "/usr/bin/lxc-copy", "create": "/usr/bin/lxc-create",
    "attach": "/usr/bin/lxc-attach", "execute": "/usr/bin/lxc-execute",
    "cgroup": "/usr/bin/lxc-cgroup",
    "download": "/usr/share/lxc/templates/lxc-download",
}

def download_template(mirror):
    parsed = urlsplit(mirror if "://" in mirror else "//" + mirror)
    private = os.path.join(APP_ROOT, "templates", "lxc-download-mirror")
    if parsed.path.rstrip("/") == "/lxc-images" and os.path.isfile(private):
        return private, parsed.netloc
    return LXC_CMDS["download"], parsed.netloc


def run_lxc(bin_key, args, timeout=30):
    binary = LXC_CMDS.get(bin_key, bin_key)
    # 不加 -P，让 LXC 用默认路径 /var/lib/lxc（fnOS 系统默认）
    # 容器 rootfs 在 ZFS（/vol2/lxc），config 在 /var/lib/lxc/（符号链接到 /vol2/lxc），
    # 状态文件在 /var/lib/lxc/，LXC 读取 /var/lib/lxc/{name}/config 时会解析符号链接找到 rootfs。
    if os.geteuid() != 0 and bin_key in LXC_CMDS:
        full_cmd = ["sudo", "-n", binary] + [str(a) for a in args]
    else:
        full_cmd = [binary] + [str(a) for a in args]
    try:
        r = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
        return {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr}
    except FileNotFoundError:
        # Fallback: try to find binary via PATH or relative to LXC_PATH
        bin_name = os.path.basename(binary)
        if not os.path.exists(binary):
            # Try PATH-resolved version
            path_bin = shutil.which(bin_name)
            if path_bin:
                if os.geteuid() != 0 and bin_key in LXC_CMDS:
                    full_cmd = ["sudo", "-n", path_bin] + [str(a) for a in args]
                else:
                    full_cmd = [path_bin] + [str(a) for a in args]
                try:
                    r = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
                    return {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr}
                except FileNotFoundError:
                    pass
            # Try relative to LXC_PATH/../cmd/
            cmd_dir = os.path.join(os.path.dirname(LXC_PATH.rstrip("/")), "cmd")
            fallback = os.path.join(cmd_dir, bin_name)
            if os.path.exists(fallback):
                if os.geteuid() != 0 and bin_key in LXC_CMDS:
                    full_cmd = ["sudo", "-n", fallback] + [str(a) for a in args]
                else:
                    full_cmd = [fallback] + [str(a) for a in args]
                try:
                    r = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
                    return {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr}
                except FileNotFoundError:
                    pass
            # Fallback: try relative to this script's cmd/ directory
            script_cmd_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cmd"))
            script_fallback = os.path.join(script_cmd_dir, bin_name)
            if os.path.exists(script_fallback):
                if os.geteuid() != 0 and bin_key in LXC_CMDS:
                    full_cmd = ["sudo", "-n", script_fallback] + [str(a) for a in args]
                else:
                    full_cmd = [script_fallback] + [str(a) for a in args]
                try:
                    r = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
                    return {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr}
                except FileNotFoundError:
                    pass
            # Fallback: try script's grandparent directory /cmd
            # e.g. /var/apps/fnlxc/target/../../cmd → /var/apps/fnlxc/cmd/
            grandparent_cmd = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "cmd")
            grandparent_fallback = os.path.join(grandparent_cmd, bin_name)
            if os.path.exists(grandparent_fallback):
                if os.geteuid() != 0 and bin_key in LXC_CMDS:
                    full_cmd = ["sudo", "-n", grandparent_fallback] + [str(a) for a in args]
                else:
                    full_cmd = [grandparent_fallback] + [str(a) for a in args]
                try:
                    r = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
                    return {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr}
                except FileNotFoundError:
                    pass
        return {"code": -2, "stdout": "", "stderr": f"命令未找到: {binary}"}
    except subprocess.TimeoutExpired:
        return {"code": -1, "stdout": "", "stderr": "命令超时"}
    except Exception as e:
        return {"code": -3, "stdout": "", "stderr": str(e)}

# lxc 命令专用线程池：默认 executor 只有 min(32, cpu+4) 个线程，容器一多列表接口就把它占满，
# 其他请求（甚至终端）全部排队。独立一个池，互不干扰。
# （ThreadPoolExecutor 已在文件头导入；_summary_workers / _disk_workers 是部署分支自己的专用池，互不影响）
_LXC_EXECUTOR = ThreadPoolExecutor(max_workers=16, thread_name_prefix="lxc-cmd")


async def async_run_lxc(bin_key, args, timeout=30):
    """异步包装：在 executor 线程池执行 run_lxc，不阻塞事件循环"""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_LXC_EXECUTOR, run_lxc, bin_key, args, timeout)


async def async_call(fn, *args, **kwargs):
    """把任意阻塞函数（btrfs/rsync/subprocess）丢到默认 executor，不卡事件循环"""
    import functools
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, functools.partial(fn, *args, **kwargs))

async def async_list_containers():
    rows = parse_container_states(await async_run_lxc("ls", ["--fancy"], timeout=5))
    loop = asyncio.get_running_loop()
    summaries = await asyncio.gather(*(
        loop.run_in_executor(_summary_workers, get_container_summary, name, state)
        for name, state in rows
    ))
    tasks = await loop.run_in_executor(_summary_workers, list_container_tasks)
    return merge_container_tasks(summaries, tasks)


_summary_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="lxc-summary")

async def async_get_container_info(name):
    """异步版 get_container_info — 委托至同步版"""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_LXC_EXECUTOR, get_container_info, name)


def _forget_container_samples(name):
    """删除容器后清理 CPU/网速采样缓存，避免按容器名的 dict 永久残留"""
    try:
        with _prev_network_lock:
            _prev_network.pop(name, None)
        with _prev_cpu_lock:
            _prev_cpu.pop(name, None)
    except Exception:
        pass

def parse_int(text, default=0):
    try: return int(text)
    except: return default

# ── Settings ─────────────────────────────────────

def load_settings():
    s = dict(DEFAULT_SETTINGS)
    if os.path.isfile(SETTINGS_FILE):
        with open(SETTINGS_FILE) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    s[k.strip()] = v.strip()
    return s

def save_settings(updates):
    s = load_settings()
    # 防止配置注入：键值都不能含换行等控制字符（也保证设置镜像能通过校验）
    for k, v in updates.items():
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in str(k) + str(v)):
            raise ValueError(f"设置项不能包含换行或控制字符: {k}")
    s.update(updates)
    os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
    with open(SETTINGS_FILE, "w") as f:
        for k, v in s.items():
            f.write(f"{k}={v}\n")
    mirror_settings(s)
    return s


def mirror_settings(settings):
    """把设置以 root 0600 镜像到 /var/lib/lxcmanager（应用目录之外），供升级/重装后找回。
    失败只记 WARNING，不影响保存本身。返回是否写入。"""
    if not _is_root():
        return False
    try:
        _hostenv.write_settings_mirror(settings)
        return True
    except Exception as e:
        logger.warning("写入设置镜像 %s 失败: %s", _hostenv.SETTINGS_MIRROR, e)
        return False


def sync_settings_mirror():
    """启动时把现有配置同步一次到镜像（老版本升级上来、从未保存过设置时也能建立镜像）。"""
    if not os.path.isfile(SETTINGS_FILE):
        return False
    settings = {}
    with open(SETTINGS_FILE, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                settings[k.strip()] = v.strip()
    return mirror_settings(settings)

def ensure_storage(pool=None, lxc_path=None, backup_path=None, cache_dir=None):
    """确保存储目录存在，并在 btrfs 上准备好 LXC_PATH 顶层子卷

    Args:
        pool: 存储卷名（如 "vol1"）
        lxc_path: LXC 容器根目录
        backup_path: 备份存储目录
        cache_dir: 模板缓存目录
    """
    import pwd as _pwd
    import grp as _grp

    dirs = []
    if lxc_path:
        dirs.append(lxc_path)
    # 只有默认备份目录 <lxc_path>/bak 由应用创建并授权；用户自定义的备份目录必须已存在
    # （handle_put_settings 已校验），不创建、也不改它的属主/ACL
    if backup_path and is_default_backup_path(backup_path, lxc_path):
        dirs.append(backup_path)
    # 模板路径同理：只有默认 <lxc_path>/template 自动创建并授权
    if cache_dir and is_default_cache_dir(cache_dir, lxc_path):
        dirs.append(cache_dir)

    for d in dirs:
        if d == lxc_path and fs_type_of(os.path.dirname(os.path.abspath(d)) or "/") == "btrfs" and not os.path.exists(d):
            rc, _, err = btrfs_run(["subvolume", "create", d], timeout=60)
            if rc != 0:
                logger.info("子卷创建失败，改用目录: %s", err.strip()[:200])
                os.makedirs(d, exist_ok=True)
        else:
            os.makedirs(d, exist_ok=True)
        try:
            uid = _pwd.getpwnam("admin").pw_uid
            gid = _grp.getgrnam("Users").gr_gid
            os.chown(d, uid, gid)
        except Exception:
            pass
        # ACL: g+Users:rwx（改用列表传参避免 shell 注入）
        subprocess.run(["setfacl", "-m", "g:Users:rwx", d], capture_output=True)
        subprocess.run(["setfacl", "-m", "d:g:Users:rwx", d], capture_output=True)

    # btrfs 模式：记录顶层是否为子卷（容器子卷不依赖它，仅提示）
    if lxc_path:
        try:
            if fs_type_of(lxc_path) == "btrfs":
                logger.info("LXC_PATH=%s 是 btrfs（子卷=%s）", lxc_path, subvol_is(lxc_path))
        except Exception as e:
            logger.warning("ensure_storage 子卷检查异常: %s", e)

# ── Config metadata helpers ──────────────────────

CONFIG_META_KEYS = {
    "description": "#container_description",
    "webui_url": "#container_webui",
    "container_order": "#container_order",
    "support_link": "#container_supportlink",
    "donate_link": "#container_donatelink",
}

def read_metadata(name):
    """从容器 config 注释中读取元数据"""
    config_path = os.path.join(LXC_PATH, name, "config")
    meta = {"description": "", "webui_url": "", "container_order": 0,
            "support_link": "", "donate_link": ""}
    if not os.path.isfile(config_path):
        return meta, None
    try:
        with open(config_path) as f:
            for line in f:
                line = line.strip()
                for key, prefix in CONFIG_META_KEYS.items():
                    if line.startswith(prefix + "="):
                        meta[key] = line[len(prefix)+1:]
                        if key == "container_order":
                            meta[key] = parse_int(meta[key])
    except Exception as e:
        return meta, str(e)
    return meta, None

def write_metadata(name, key, value):
    """"写入元数据到容器 config，以 #key=value 注释形式"""
    config_path = os.path.join(LXC_PATH, name, "config")
    prefix = CONFIG_META_KEYS.get(key)
    if not prefix:
        return False, f"未知元数据: {key}"
    # 元数据直接写进 LXC config；值里带换行就能追加任意 lxc.* 配置行（如 lxc.hook.*，以 root 执行）
    value = str(value if value is not None else "")
    if "\n" in value or "\r" in value or "\x00" in value:
        return False, "元数据不能包含换行符"
    if not os.path.isfile(config_path):
        return False, "配置文件未找到"
    try:
        with open(config_path) as f:
            lines = f.readlines()
        found = False
        new_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(prefix + "="):
                if value:
                    new_lines.append(f"{prefix}={value}\n")
                found = True
            else:
                new_lines.append(line)
        if not found and value:
            new_lines.append(f"{prefix}={value}\n")
        # Remove empty meta line if clearing
        if not value and found:
            pass  # already handled above
        with open(config_path, "w") as f:
            f.writelines(new_lines)
        return True, None
    except Exception as e:
        return False, str(e)

def delete_metadata(name, key):
    """删除元数据"""
    return write_metadata(name, key, "")

# ── Container parsing (enhanced) ─────────────────

def parse_container_states(result):
    """解析 LXC 列表，保留容器名称与状态，过滤旧式快照容器。"""
    if result["code"] != 0:
        return []
    rows = []
    for line in result["stdout"].strip().splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 2 and "-snap-" not in fields[0] and validate_container_name(fields[0]):
            rows.append((fields[0], fields[1].lower()))
    return rows


def sort_container_summaries(summaries):
    return sorted(summaries, key=lambda c: (c["container_order"], c["name"]))


def get_container_summary(name, state=None):
    # 只有单容器查询才尝试进入容器来补查 IP。
    info, _ = get_container_info(name, allow_ip_attach=state is None)
    if info is None:
        if state is None:
            return None
        # 容器可能在 ls 与 info 之间停止或删除；不要丢掉整个列表。
        info = empty_container_info(name)
    keys = ("name", "state", "ipv4", "ipv6", "pid", "autostart", "os", "release",
            "memory_used", "memory_limit", "cpu_usage", "cpu_cores", "processes",
            "uptime", "created_at", "snapshots", "backups", "network_rx", "network_tx",
            "network_rx_rate", "network_tx_rate", "disk_used", "disk_limit", "backend_type")
    summary = {key: info[key] for key in keys}
    if summary["state"] == "unknown" and state is not None:
        summary["state"] = state
    summary["ips"] = info["ip"]
    meta, _ = read_metadata(name)
    summary.update((key, meta[key]) for key in ("description", "webui_url", "container_order"))
    return summary


def list_containers():
    rows = parse_container_states(run_lxc("ls", ["--fancy"], timeout=5))
    return merge_container_tasks(get_container_summary(name, state) for name, state in rows)


# ── Cgroup helpers ──────────────────────────────

# ── CPU/Network rate tracking ──
_prev_cpu = {}
_prev_cpu_lock = threading.Lock()

def read_cgroup_cpu_percent(name):
    """从 cgroup v2 计算 CPU 使用率百分比（两次采样差值 / 时间差 / 核心数）"""
    path = f"/sys/fs/cgroup/lxc.payload.{name}/cpu.stat"
    usage = 0
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("usage_usec"):
                    usage = int(line.split()[1])
    except (FileNotFoundError, OSError, ValueError):
        return 0.0

    now = time.time()
    cpu_cores = read_container_cpu_cores(name)
    if cpu_cores < 1:
        cpu_cores = 1

    with _prev_cpu_lock:
        prev = _prev_cpu.get(name)
        _prev_cpu[name] = (now, usage)
        if prev is not None:
            prev_time, prev_usage = prev
            dt = now - prev_time
            du = usage - prev_usage
            if dt > 0 and du >= 0:
                # usage_usec per second / 1_000_000 / num_cores * 100
                pct = (du / dt) / 1_000_000 / cpu_cores * 100.0
                return min(pct, 100.0)
    return 0.0

def read_cgroup_memory(name):
    """从 cgroup v2 直读内存使用和限制（字节数）"""
    used_path = f"/sys/fs/cgroup/lxc.payload.{name}/memory.current"
    limit_path = f"/sys/fs/cgroup/lxc.payload.{name}/memory.max"
    used, limit = 0, 0
    try:
        with open(used_path) as f:
            used = int(f.read().strip())
    except (FileNotFoundError, OSError, ValueError):
        pass
    try:
        with open(limit_path) as f:
            val = f.read().strip()
            if val.isdigit():
                limit = int(val)
    except (FileNotFoundError, OSError, ValueError):
        pass
    return used, limit

def read_container_cpu_cores(name):
    """从容器配置读取分配的 CPU 核心数"""
    config_path = get_container_config_path(name)
    try:
        with open(config_path) as f:
            for line in f:
                stripped = line.strip()
                # cgroup v2: lxc.cgroup2.cpu.max = quota period
                # quota/period = core count  (e.g. 100000 100000 = 1 core)
                if stripped.startswith("lxc.cgroup2.cpu.max") and "=" in stripped:
                    val = stripped.split("=", 1)[1].strip()
                    parts = val.split()
                    if len(parts) == 2:
                        quota, period = parts[0], parts[1]
                        try:
                            q, p = int(quota), int(period)
                            if p > 0 and q > 0:
                                return max(1, round(q / p))
                        except ValueError:
                            pass
                # cgroup v1 or cpuset: lxc.cgroup.cpuset.cpus = 0,1
                if stripped.startswith(("lxc.cgroup.cpuset.cpus", "lxc.cgroup2.cpuset.cpus")) and "=" in stripped:
                    val = stripped.split("=", 1)[1].strip()
                    cores = set()
                    for part in val.split(","):
                        part = part.strip()
                        if not part:
                            continue
                        if "-" in part:
                            try:
                                lo, hi = part.split("-", 1)
                                cores.update(range(int(lo), int(hi) + 1))
                            except ValueError:
                                pass
                        else:
                            try:
                                cores.add(int(part))
                            except ValueError:
                                pass
                    if cores:
                        return len(cores)
    except (FileNotFoundError, OSError):
        pass
    return 0


_SIZE_RE = re.compile(r"(\d+)\s*([KMGT]?)i?B?", re.I)


def parse_size_bytes(text):
    """cgroup 风格的大小（4G / 512M / 1073741824 / max）→ 字节；max 或无法解析返回 0。"""
    m = _SIZE_RE.fullmatch(str(text or "").strip())
    if not m:
        return 0
    return int(m.group(1)) * {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}[m.group(2).upper()]


def read_config_memory_limit(name):
    """config 里配置的内存上限（字节，0 = 不限）。停止的容器也能读到。"""
    try:
        with open(get_container_config_path(name)) as f:
            vals = _parse_config_values(f.readlines())
    except OSError:
        return 0
    for key in ("lxc.cgroup2.memory.max", "lxc.cgroup.memory.limit_in_bytes"):
        if vals.get(key):
            return parse_size_bytes(vals[key][-1])
    return 0


LIMIT_KEYS = ("lxc.cgroup2.memory.max", "lxc.cgroup.memory.limit_in_bytes",
              "lxc.cgroup2.cpu.max", "lxc.cgroup.cpuset.cpus", "lxc.cgroup2.cpuset.cpus")
MIN_MEMORY_BYTES = 64 << 20
CPUSET_RE = re.compile(r"\d+(-\d+)?(,\d+(-\d+)?)*")


def _limits_from_body(body, current_cores, current_mem):
    """解析请求，返回 (cores, cpuset, mem_bytes, 错误)；cores/mem 为 0 表示不限。"""
    cores, cpuset, mem = current_cores, "", current_mem
    if "cpu_limit" in body:
        try:
            cores = int(body["cpu_limit"] or 0)
        except (TypeError, ValueError):
            return None, None, None, "cpu_limit 必须是整数（核心数，0 = 不限）"
    elif "cpu" in body:                       # 旧字段：核心数或 cpuset
        cpu = str(body.get("cpu") or "").strip()
        if cpu.isdigit() or not cpu:
            cores = int(cpu or 0)
        elif CPUSET_RE.fullmatch(cpu):
            cores, cpuset = 0, cpu
        else:
            return None, None, None, "CPU 格式无效（需为核心数或 0-3 / 0,2 这样的 CPU 列表）"
    if "memory_limit" in body:
        try:
            mem = int(body["memory_limit"] or 0)
        except (TypeError, ValueError):
            return None, None, None, "memory_limit 必须是整数（字节，0 = 不限）"
    elif "memory" in body:                    # 旧字段：MB
        try:
            mem = int(body.get("memory") or 0) << 20
        except (TypeError, ValueError):
            return None, None, None, "memory 必须是数字（MB）"
    host_cores = os.cpu_count() or 1
    if cores < 0 or cores > host_cores:
        return None, None, None, f"CPU 核心数需在 0～{host_cores} 之间（0 = 不限）"
    if mem < 0 or (mem and mem < MIN_MEMORY_BYTES):
        return None, None, None, "内存上限至少 64 MB（0 = 不限）"
    return cores, cpuset, mem, None


def set_container_limits(name, body):
    """写 config 里的 CPU / 内存限制（只用 cgroup v2 键），运行中的容器同时用 lxc-cgroup 在线生效。

    返回 (ok, 错误, 结果)；结果为 None 表示请求本身无效。"""
    config_path = get_container_config_path(name)
    try:
        with open(config_path, encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return False, "配置文件未找到", None
    except OSError as e:
        return False, f"读取配置失败: {e}", {}
    cores, cpuset, mem, err = _limits_from_body(body, read_container_cpu_cores(name), read_config_memory_limit(name))
    if err:
        return False, err, None
    kept = []
    for line in lines:
        key, sep, _ = line.strip().partition("=")
        if sep and key.strip() in LIMIT_KEYS:
            continue
        kept.append(line)
    if kept and not kept[-1].endswith("\n"):
        kept[-1] += "\n"
    mem_val = (f"{mem >> 20}M" if mem % (1 << 20) == 0 else str(mem)) if mem else ""
    cpu_val = f"{cores * 100000} 100000" if cores else ""
    if mem_val:
        kept.append(f"lxc.cgroup2.memory.max = {mem_val}\n")
    if cpu_val:
        kept.append(f"lxc.cgroup2.cpu.max = {cpu_val}\n")
    if cpuset:
        kept.append(f"lxc.cgroup2.cpuset.cpus = {cpuset}\n")
    tmp = config_path + ".fnlxc-tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(kept)
        os.replace(tmp, config_path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, f"写入配置失败: {e}", {}
    logger.info("容器 %s 资源限制: CPU=%s 内存=%s", name, cores or cpuset or "不限", mem_val or "不限")

    result = {"cpu_limit": cores, "cpuset": cpuset, "memory_limit": mem, "live": False, "live_error": ""}
    if _container_running(name):
        errs = []
        for key, val in (("memory.max", str(mem) if mem else "max"),
                         ("cpu.max", cpu_val or "max 100000")):
            r = run_lxc("cgroup", ["-n", name, key, val], timeout=30)
            if r.get("code") != 0:
                errs.append(f"{key}: {(r.get('stderr') or r.get('stdout') or '失败').strip()[-200:]}")
        if cpuset:
            errs.append("CPU 列表需重启容器后生效")
        result["live"] = not errs
        result["live_error"] = "；".join(errs)
        if errs:
            logger.warning("容器 %s 资源限制在线生效失败: %s", name, result["live_error"])
    if not _container_running(name):
        result["message"] = "资源限制已保存，下次启动生效"
    elif result["live"]:
        result["message"] = "资源限制已保存并立即生效"
    else:
        result["message"] = f"资源限制已保存，重启容器后生效（在线生效失败：{result['live_error']}）"
    return True, "", result

_DISK_CACHE_TTL = 300
_DISK_RETRY_TTL = 60
_disk_cache = {}
_disk_pending = set()
_disk_lock = threading.Lock()
_disk_workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lxc-disk")


def _measure_disk_usage(rootfs, identity, previous):
    size, ttl = previous, _DISK_RETRY_TTL
    try:
        # Apparent bytes, matching the original UI. Stay on the root filesystem
        # and skip guest runtime directories, including same-filesystem mounts there.
        excludes = ["--exclude=" + os.path.join(glob.escape(rootfs), d)
                    for d in ("proc", "sys", "dev", "run")]
        result = subprocess.run(
            ["du", "-sbx", *excludes, "--", rootfs],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0 and result.stdout:
            size = int(result.stdout.split()[0])
            ttl = _DISK_CACHE_TTL
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    finally:
        with _disk_lock:
            _disk_pending.remove(rootfs)
            _disk_cache.pop(rootfs, None)
            _disk_cache[rootfs] = (identity, time.monotonic() + ttl, size)
            if len(_disk_cache) > 512:
                del _disk_cache[next(iter(_disk_cache))]


def cached_disk_usage(rootfs):
    rootfs = os.path.abspath(rootfs)
    try:
        st = os.stat(rootfs)
        if not stat.S_ISDIR(st.st_mode):
            return 0
    except OSError:
        return 0
    identity = (st.st_dev, st.st_ino)
    with _disk_lock:
        cached_identity, expires, size = _disk_cache.get(rootfs, (None, 0, 0))
        if cached_identity != identity:
            expires, size = 0, 0
        if expires <= time.monotonic() and rootfs not in _disk_pending and len(_disk_pending) < 16:
            _disk_pending.add(rootfs)
            _disk_workers.submit(_measure_disk_usage, rootfs, identity, size)
        return size


def count_snapshot_dirs(name, managed):
    if managed:
        directory = os.path.join(LXC_PATH, name, SNAP_DIRNAME)
        prefix = ""
    else:
        directory = LXC_PATH
        prefix = f"{name}-snap-"
    try:
        with os.scandir(directory) as entries:
            return sum(entry.name.startswith(prefix) and entry.is_dir() for entry in entries)
    except OSError:
        return 0


def count_backup_files(directory):
    try:
        with os.scandir(directory) as entries:
            return sum(entry.name.endswith(".zfs.xz") and entry.is_file() for entry in entries)
    except OSError:
        return 0


def container_stats(rows):
    running = sum(state == "running" for _, state in rows)
    frozen = sum(state == "frozen" for _, state in rows)
    snapshots = sum(count_snapshot_dirs(name, container_is_zfs(name)) for name, _ in rows)
    backups = 0
    try:
        with os.scandir(load_settings()["backup_path"]) as entries:
            backups = sum(count_backup_files(entry.path) for entry in entries if entry.is_dir())
    except OSError:
        pass
    restoring = sum(t["status"] == "running" for t in list_container_tasks().values())
    return {"total": len(rows), "running": running, "frozen": frozen,
            "stopped": len(rows) - running - frozen, "snapshots": snapshots, "restoring": restoring,
            "backups": backups, "lxc_path": LXC_PATH, "lxc_version": "",
            "storage_volume": ZFS_POOL or ""}  # 仅供概览「存储位置」展示


def read_rootfs_os(rootfs):
    rootfs = os.path.realpath(rootfs)
    try:
        path = os.path.realpath(os.path.join(rootfs, "etc", "os-release"))
        if os.path.commonpath((rootfs, path)) != rootfs:
            return ""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return ""
            values = dict(line.split("=", 1) for line in f.read(8192).splitlines() if "=" in line)
        return values.get("PRETTY_NAME", values.get("NAME", "")).strip('"\'')
    except (OSError, ValueError):
        return ""


def read_container_uptime(pid):
    if pid <= 0:
        return ""
    try:
        with open(f"/proc/{pid}/stat") as f:
            start_ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/uptime") as f:
            seconds = max(0, int(float(f.read().split()[0]) - start_ticks / os.sysconf("SC_CLK_TCK")))
    except (OSError, ValueError, IndexError):
        return ""
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    return (f"{days}天" if days else "") + f"{hours}时{seconds // 60}分"


def empty_container_info(name):
    return {"name": name, "state": "unknown", "pid": 0, "ip": [],
            "ipv4": [], "ipv6": [],
            "memory_used": 0, "memory_limit": 0, "cpu_usage": 0, "cpu_cores": 0,
            "autostart": False, "os": "", "release": "", "uptime": "",
            "created_at": "", "processes": 0, "snapshots": 0, "backups": 0,
            "network_rx": 0, "network_tx": 0,
            "network_rx_rate": 0, "network_tx_rate": 0,
            "disk_used": 0, "disk_limit": 0, "backend_type": "dir"}


def read_lxc_status(name, *, raw_stats=False):
    args = ["-n", name]
    if raw_stats:
        args.append("-H")  # lxc-info --no-humanize: use exact byte counters.
    result = run_lxc("info", args, timeout=3)
    if result["code"] != 0:
        return None, result["stderr"] or "无法读取容器状态"

    info = empty_container_info(name)
    seen_network = set()
    byte_fields = {"memory use": "memory_used", "memory limit": "memory_limit",
                   "rx bytes": "network_rx", "tx bytes": "network_tx"}
    units = {"kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4,
             "kb": 1024, "mb": 1024**2, "gb": 1024**3, "tb": 1024**4}
    for line in result["stdout"].splitlines():
        key, sep, val = line.partition(":")
        if not sep:
            continue
        key, val = key.strip().lower(), val.strip()
        if key == "name": info["name"] = val
        elif key == "state": info["state"] = val.lower()
        elif key == "pid": info["pid"] = parse_int(val)
        elif key == "ip": info["ip"].extend(val.split())
        elif key == "processes": info["processes"] = parse_int(val)
        elif key == "autostart": info["autostart"] = val.lower() == "yes"
        elif key == "created": info["created_at"] = val
        elif key == "os": info["os"] = val
        elif key == "release": info["release"] = val
        elif key == "uptime": info["uptime"] = val
        elif key in byte_fields:
            match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(?:\s*(\w+))?", val)
            if match:
                amount, unit = match.groups()
                quantity = int(amount) if amount.isdigit() else float(amount)
                value = int(quantity * units.get((unit or "").lower(), 1))
                field = byte_fields[key]
                if field.startswith("network_"):
                    info[field] += value  # one pair per reported link
                    seen_network.add(field)
                else:
                    info[field] = value
    info["has_network_counters"] = len(seen_network) == 2
    return info, None


def read_io_counters(cgroup):
    """Return cumulative block I/O bytes, or None when this host exposes no io.stat."""
    read, written = 0, 0
    try:
        with open(os.path.join(cgroup, "io.stat")) as f:
            for line in f:
                fields = dict(part.split("=", 1) for part in line.split()[1:] if "=" in part)
                read += int(fields.get("rbytes", 0))
                written += int(fields.get("wbytes", 0))
    except (OSError, ValueError):
        return None, None
    return read, written


def metrics_cgroup(name, pid):
    base = "/sys/fs/cgroup"
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            for line in f:
                if not line.startswith("0::"):
                    continue
                parts = line[3:].strip().strip("/").split("/")
                for i, part in enumerate(parts):
                    if part == f"lxc.payload.{name}" or (
                        part in ("lxc", "lxc.payload") and parts[i + 1:i + 2] == [name]
                    ):
                        end = i + (1 if part == f"lxc.payload.{name}" else 2)
                        return os.path.join(base, *parts[:end])
    except OSError:
        pass
    return os.path.join(base, f"lxc.payload.{name}")


def collect_container_metrics(name):
    info, error = read_lxc_status(name, raw_stats=True)
    if info is None:
        return None, error
    sample = dict(state=info["state"], pid=info["pid"], sampled_at=time.monotonic(),
                  cpu_usec=None, cpu_cores=None, memory=None, rx=None, tx=None, read=None, write=None)
    if info["state"] not in ("running", "frozen"):
        return sample, None
    cgroup = metrics_cgroup(name, info["pid"])
    try:
        with open(os.path.join(cgroup, "cpu.stat")) as f:
            for line in f:
                key, value = line.split(None, 1)
                if key == "usage_usec":
                    sample["cpu_usec"] = int(value)
                    break
    except (OSError, ValueError):
        pass
    sample["cpu_cores"] = read_container_cpu_cores(name) or os.cpu_count() or 1
    try:
        with open(os.path.join(cgroup, "memory.current")) as f:
            sample["memory"] = int(f.read().strip())
    except (OSError, ValueError):
        sample["memory"] = info["memory_used"] or None
    if info["has_network_counters"]:
        sample["rx"], sample["tx"] = info["network_rx"], info["network_tx"]
    sample["read"], sample["write"] = read_io_counters(cgroup)
    return sample, None


_metrics_workers = ThreadPoolExecutor(max_workers=8, thread_name_prefix="lxc-metrics")


def collect_all_container_metrics():
    """批量监控：一次 lxc-ls 列出全部容器，只对 running/frozen 的并行采样（停止的容器不采）。

    返回 {"sampled_at": 墙钟秒, "containers": {name: 同单容器 metrics 字段}, "states": {name: state}}；
    states 覆盖全部容器，前端据此区分“已停止”（保留缓冲）与“已删除”（丢弃缓冲）。"""
    rows = parse_container_states(run_lxc("ls", ["--fancy"], timeout=5))
    states = dict(rows)
    active = [name for name, state in rows if state in ("running", "frozen")]
    containers = {}
    for name, (sample, _error) in zip(active, _metrics_workers.map(collect_container_metrics, active)):
        if sample is None:
            continue  # 采样期间容器消失：保留 ls 给出的状态，不出点
        states[name] = sample["state"]
        if sample["state"] in ("running", "frozen"):
            containers[name] = sample
    return {"sampled_at": time.time(), "containers": containers, "states": states}


def get_container_info(name, allow_ip_attach=True):
    """读取状态和实时计数；磁盘占用在独立线程中刷新。"""
    info, error = read_lxc_status(name)
    if info is None:
        return None, error
    info.pop("has_network_counters")

    # 创建时间兜底：用容器目录的 mtime
    if not info["created_at"]:
        try:
            info["created_at"] = str(int(os.stat(os.path.join(LXC_PATH, name)).st_mtime))
        except Exception:
            pass

    # Fallback: read autostart from config file (lxc-info may not output it in LXC 5.0+)
    config_path = os.path.join(LXC_PATH, name, "config")
    try:
        with open(config_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("lxc.start.auto"):
                    val = line.split("=", 1)[-1].strip()
                    info["autostart"] = val in ("1", "yes", "true")
                    break
    except: pass

    # Fallback: get IPs via lxc-attach + ip addr (with timeout to avoid hanging)
    if info["state"] == "running" and not info["ip"]:
        if allow_ip_attach:
            try:
                r = run_lxc("attach", ["-n", name, "--", "ip", "addr", "show"], 5)
                if r["code"] == 0:
                    for line in r["stdout"].split("\n"):
                        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", line)
                        if m:
                            info["ip"].append(m.group(1))
                        m6 = re.search(r"inet6\s+([0-9a-f:]+)", line)
                        if m6:
                            addr = m6.group(1)
                            if addr not in info["ipv6"]:
                                info["ipv6"].append(addr)
            except Exception:
                pass
        # Also try via dnsmasq leases file (multiple possible paths)
        if not info["ip"]:
            for leases_path in (
                "/var/lib/misc/dnsmasq.lxcbr0.leases",
                "/var/lib/dnsmasq/dnsmasq.leases",
                "/run/dnsmasq/dnsmasq.leases",
                "/var/lib/dhcp/dhclient.leases",
            ):
                try:
                    with open(leases_path) as f:
                        for line in f:
                            parts = line.split()
                            # dnsmasq format: type timestamp IP MAC hostname client-id
                            if len(parts) >= 4 and parts[3] == name:
                                info["ip"].append(parts[2])
                                break
                except Exception:
                    pass

    # Separate IPv4 and IPv6
    for addr in info["ip"]:
        if ":" in addr:
            if addr not in info["ipv6"]:
                info["ipv6"].append(addr)
        elif "." in addr:
            if addr not in info["ipv4"]:
                info["ipv4"].append(addr)

    rootfs = get_container_rootfs(name)
    info["os"] = read_rootfs_os(rootfs) or info["os"]
    info["arch"] = os.uname().machine
    if info["state"] in ("running", "frozen"):
        info["uptime"] = read_container_uptime(info["pid"]) or info["uptime"]
    managed = container_is_zfs(name)
    info["snapshots"] = count_snapshot_dirs(name, managed)

    # MAC 与权限模式：从 config 读真实值，前端元数据页据此回填
    info["privileged"] = True
    info["devices"] = {"gpu": "", "tun": False, "fuse": False}
    info["nesting"] = {"nesting": True, "configurable": False}
    try:
        _cfg = get_container_config_path(name)
        if os.path.isfile(_cfg):
            with open(_cfg) as _f:
                _has_idmap = False
                _cfg_lines = _f.readlines()
                info["devices"] = container_devices_from_lines(_cfg_lines)
                info["nesting"] = container_nesting_from_lines(_cfg_lines)
                for _line in _cfg_lines:
                    _t = _line.strip()
                    if _t.startswith("lxc.net.0.hwaddr"):
                        info["mac"] = _t.split("=", 1)[1].strip()
                    elif _t.startswith("lxc.arch") and "=" in _t:
                        info["arch"] = _t.split("=", 1)[1].strip() or info["arch"]
                    elif _t.startswith("lxc.idmap"):
                        _has_idmap = True
                info["privileged"] = not _has_idmap
    except Exception:
        pass

    info["backend_type"] = "btrfs" if managed and STORAGE_IS_BTRFS else "dir"
    info["zfs_dataset"] = (zfs_container_dataset(name) or "") if managed else ""
    info["backups"] = count_backup_files(os.path.join(load_settings()["backup_path"], name))
    info["disk_used"] = cached_disk_usage(rootfs)

    # Network rate: compute delta from previous sample
    now = time.time()
    rx = info.get("network_rx", 0)
    tx = info.get("network_tx", 0)
    with _prev_network_lock:
        prev = _prev_network.get(name)
        if prev is not None:
            prev_time, prev_rx, prev_tx = prev
            dt = now - prev_time
            if dt > 0:
                info["network_rx_rate"] = max(0, int((rx - prev_rx) / dt))
                info["network_tx_rate"] = max(0, int((tx - prev_tx) / dt))
        _prev_network[name] = (now, rx, tx)

    # Cgroup v2 直读 CPU/内存
    info["cpu_usage"] = read_cgroup_cpu_percent(name)
    info["cpu_cores"] = read_container_cpu_cores(name)
    info["memory_limit_config"] = read_config_memory_limit(name)
    mem_used, mem_limit = read_cgroup_memory(name)
    if mem_used > 0:
        info["memory_used"] = mem_used
    if mem_limit > 0:
        info["memory_limit"] = mem_limit

    return info, None

# ── Network apply ──────────────────────────────

def apply_container_network(name):
    """根据 settings 的 host_interface 自动设置容器网络模式（macvlan/veth）
    如果容器 config 已有 lxc.net.0.type 配置则跳过（如 Proxmox 模板创建时已设）"""
    settings = load_settings()
    config_path = get_container_config_path(name)
    if not os.path.isfile(config_path):
        logger.warning("apply_network: 配置不存在 %s", config_path)
        return
    try:
        with open(config_path) as f:
            lines = f.readlines()
    except Exception as e:
        logger.warning("apply_network: 读取配置失败 %s", e)
        return

    # 如果已有 lxc.net.0.type 配置，不做覆盖
    for line in lines:
        if line.strip().startswith("lxc.net.0.type"):
            logger.info("apply_network: %s 已有网络配置，跳过", name)
            return

    # "auto" 是向导里的占位符，表示"不使用 macvlan"，实际应走 veth/lxcbr0
    host_iface = settings.get("host_interface", "").strip()
    if host_iface in ("", "auto"):
        host_iface = ""

    # 检测 host_interface 类型：OVS 桥 → veth+ovs，物理网卡 → macvlan
    net_extra = ""
    if host_iface:
        is_ovs = False
        try:
            r = subprocess.run(
                ["ovs-vsctl", "br-exists", host_iface],
                capture_output=True, text=True, timeout=5
            )
            is_ovs = (r.returncode == 0)
        except Exception:
            pass
        if is_ovs:
            # OVS 桥：LXC 原生支持（is_ovs_bridge 检测 /sys/class/net/<br>/bridge
            # 不存在即视为 OVS），veth 建好后自动 ovs-vsctl add-port，无需 hook。
            net_type = "veth"
            net_link = host_iface
            logger.info("apply_network: %s 是 OVS 桥 %s，使用原生 veth+OVS", name, host_iface)
        else:
            # 物理网卡（非 OVS）：macvlan
            net_type = "macvlan"
            net_link = host_iface
    else:
        net_type = "veth"
        net_link = "lxcbr0"

    new_lines = []
    net_0_replaced = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("lxc.net.0."):
            # Skip old net.0 lines — we replace the whole block
            continue
        new_lines.append(line)

    # Insert the new network block at the top (after includes/paths/names)
    # Find a good insertion point
    insert_idx = 0
    last_include_idx = -1
    for i, line in enumerate(new_lines):
        stripped = line.strip()
        if stripped.startswith("lxc.net."):
            break
        if stripped.startswith("lxc.include"):
            last_include_idx = i
        if stripped.startswith("lxc.start.") or stripped.startswith("lxc.tty.") or stripped.startswith("lxc.environment"):
            insert_idx = i
            break
        if stripped.startswith("lxc.apparmor") or stripped.startswith("lxc.mount") or stripped.startswith("lxc.cgroup"):
            insert_idx = i
            break
    # 未找到已知区段标签时，插在 lxc.include 之后或文件末尾
    if insert_idx == 0 and last_include_idx >= 0:
        insert_idx = last_include_idx + 1

    net_conf = (
        f"lxc.net.0.type = {net_type}\n"
        f"lxc.net.0.link = {net_link}\n"
        f"{net_extra}"
        f"lxc.net.0.flags = up\n"
    )
    if not host_iface:
        import random
        mac = "00:16:3e:{:02x}:{:02x}:{:02x}".format(
            random.randint(0, 255), random.randint(0, 255), random.randint(0, 255)
        )
        net_conf += f"lxc.net.0.hwaddr = {mac}\n"
    net_conf += "lxc.net.0.name = eth0\n"

    new_lines.insert(insert_idx, net_conf)

    try:
        with open(config_path, "w") as f:
            f.writelines(new_lines)
        logger.info("apply_network: %s → %s (link=%s)", name, net_type, net_link)
    except Exception as e:
        logger.warning("apply_network: 写入失败 %s", e)


def get_primary_interface():
    """自动检测主网络接口（第一个非 lo 的 eth 类型接口）

    注意：如果物理网卡已接入 OVS（master ovs-system），macvlan 需绑在
    OVS port 而非物理口本身，否则报 Device or resource busy。
    """
    try:
        sys_net = "/sys/class/net"
        if os.path.isdir(sys_net):
            for iface in sorted(os.listdir(sys_net)):
                if iface == "lo":
                    continue
                try:
                    with open(os.path.join(sys_net, iface, "type")) as f:
                        iftype = int(f.read().strip())
                    if iftype != 1:  # not ARPHRD_ETHER
                        continue
                    # Skip bridge/veth/docker/lxcbr/ovs* interfaces
                    if any(x in iface for x in ("br-", "docker", "veth", "lxcbr", "ovs")):
                        continue
                    # 检查是否 enslaved to OVS（macvlan 需绑在 OVS port 上）
                    master_path = os.path.join(sys_net, iface, "master")
                    if os.path.exists(master_path):
                        master = os.path.basename(os.readlink(master_path))
                        if master == "ovs-system":
                            # 找对应的 OVS port（通常叫 {iface}-ovs）
                            ovs_port = iface + "-ovs"
                            if os.path.exists(os.path.join(sys_net, ovs_port)):
                                logger.info("get_primary_interface: %s 是 OVS port，返回 %s", iface, ovs_port)
                                return ovs_port
                            # 否则跳过，尝试其他接口
                            logger.info("get_primary_interface: %s 是 OVS enslaved，跳过", iface)
                            continue
                    return iface
                except Exception:
                    continue
    except Exception:
        pass
    return "enp4s0-ovs"  # fallback


def _cleanup_ovs_leftover(name):
    """兜底清理容器残留的 OVS 端口与 veth（hook 未触发时）"""
    h = f"veth-{name}-h"
    try:
        r = subprocess.run(["ovs-vsctl", "port-to-br", h],
                           capture_output=True, text=True, timeout=5)
        br = (r.stdout or "").strip()
        if br:
            subprocess.run(["ovs-vsctl", "--if-exists", "del-port", br, h],
                           capture_output=True, timeout=5)
            logger.info("清理残留 OVS 端口 %s（桥 %s）", h, br)
    except Exception:
        pass
    try:
        subprocess.run(["ip", "link", "del", h], capture_output=True, timeout=5)
    except Exception:
        pass


def is_ovs_bridge(iface):
    """判断某个接口是不是 OVS bridge（macvlan 挂 OVS bridge 流量不通，必须走 veth+ovs）"""
    if not iface:
        return False
    try:
        r = subprocess.run(["ovs-vsctl", "br-exists", iface],
                           capture_output=True, text=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


# ── 无特权容器：uid/gid 映射 ─────────────────────────────
# 容器内 uid/gid 0..65535 映射到宿主上 root 的 subid 段。容器内 root 在宿主上
# 对应映射段的起点（例如 362144），下文统称「容器 root 的宿主 uid/gid」。
SUBID_COUNT = 65536
SUBUID_FILE = "/etc/subuid"
SUBGID_FILE = "/etc/subgid"


def _read_subid_ranges(path):
    """解析 /etc/subuid 格式的文件，返回 [(owner, start, count)]；文件不存在时返回 []。"""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return []
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) < 3:
            continue
        try:
            start, count = int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if start >= 0 and count > 0:
            rows.append((parts[0], start, count))
    return rows


def ensure_root_subid(path, count=SUBID_COUNT):
    """返回 root 在 path（/etc/subuid 或 /etc/subgid）中的映射起点。

    飞牛默认只给普通用户分配 subid，root 没有。没有足够大的 root 段时，接在现有
    全部分配之后追加一段，保证不与任何已有范围重叠。只追加一行，不改动其他内容。
    """
    rows = _read_subid_ranges(path)
    for owner, start, n in rows:
        if owner in ("root", "0") and n >= count:
            return start
    start = max([100000] + [s + n for _, s, n in rows])
    prefix = ""
    try:
        with open(path, "rb") as f:
            data = f.read()
        if data and not data.endswith(b"\n"):
            prefix = "\n"
    except FileNotFoundError:
        pass
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{prefix}root:{start}:{count}\n")
    logger.info("已为 root 分配 subid 段 %s:%s → %s", start, count, path)
    return start


class RootfsOwner:
    """容器 root 在宿主上对应的 uid/gid；特权容器为 0/0。"""

    __slots__ = ("uid", "gid", "count")

    def __init__(self, uid=0, gid=0, count=SUBID_COUNT):
        self.uid, self.gid, self.count = int(uid), int(gid), int(count)

    @property
    def unprivileged(self):
        return self.uid > 0 or self.gid > 0

    def __eq__(self, other):
        return isinstance(other, RootfsOwner) and \
            (self.uid, self.gid, self.count) == (other.uid, other.gid, other.count)

    def __repr__(self):
        return f"RootfsOwner(uid={self.uid}, gid={self.gid}, count={self.count})"

    def fix(self, path):
        """宿主 root 写进 rootfs 的文件在容器里会显示为 nobody。把映射范围外的
        属主改成容器 root，范围内的属主（容器内的其他用户）保持不变。不跟随符号链接。"""
        if not self.unprivileged:
            return False
        st = os.lstat(path)
        uid = st.st_uid if self.uid <= st.st_uid < self.uid + self.count else self.uid
        gid = st.st_gid if self.gid <= st.st_gid < self.gid + self.count else self.gid
        if (uid, gid) == (st.st_uid, st.st_gid):
            return False
        os.chown(path, uid, gid, follow_symlinks=False)
        return True


def unprivileged_owner():
    """新建无特权容器使用的映射：root 的 subuid/subgid 段（缺失时补上）。"""
    return RootfsOwner(ensure_root_subid(SUBUID_FILE), ensure_root_subid(SUBGID_FILE))


def owner_from_config_text(text):
    """从 LXC config 的 lxc.idmap 读出容器 root 的宿主 uid/gid；没有 idmap 即特权容器。"""
    uid = gid = 0
    count = SUBID_COUNT
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep or key.strip() not in ("lxc.idmap", "lxc.id_map"):
            continue
        parts = value.split()
        if len(parts) != 4 or parts[1] != "0":
            continue
        try:
            host, n = int(parts[2]), int(parts[3])
        except ValueError:
            continue
        if parts[0] == "u":
            uid, count = host, n
        elif parts[0] == "g":
            gid = host
    return RootfsOwner(uid, gid, count)


def container_rootfs_owner(name):
    try:
        with open(get_container_config_path(name), encoding="utf-8") as f:
            return owner_from_config_text(f.read())
    except OSError:
        return RootfsOwner()


def owner_from_rootfs(rootfs):
    """按 rootfs 根目录的属主推断映射：btrfs 快照、克隆和 send/receive 都会保留
    平移后的属主。属主小于 65536 时视为特权容器（rootfs 根目录本应属于 root）。"""
    st = os.stat(rootfs)
    if st.st_uid < SUBID_COUNT:
        return RootfsOwner()
    gid = st.st_gid if st.st_gid >= SUBID_COUNT else st.st_uid
    return RootfsOwner(st.st_uid, gid)


def fix_rootfs_owners(rootfs, owner, rel_paths):
    """修正宿主 root 写入 rootfs 的文件及其新建上级目录的属主（仅无特权容器）。

    rel_paths 为相对 rootfs 的路径；不存在的跳过，遇到符号链接只改链接本身、不再往下走。
    """
    if not owner.unprivileged:
        return
    for rel in rel_paths:
        cur = rootfs
        for part in [p for p in rel.split("/") if p]:
            cur = os.path.join(cur, part)
            if not os.path.lexists(cur):
                break
            try:
                owner.fix(cur)
            except OSError as e:
                logger.warning("修正 %s 属主失败: %s", cur, e)
            if os.path.islink(cur):
                break


NETWORK_WRITTEN_PATHS = (
    "etc/netplan/01-netcfg.yaml",
    "etc/network/interfaces.d/eth0",
    "etc/network/interfaces",
)
# 从模板创建时由宿主写入 rootfs 的全部文件（含 NETWORK_WRITTEN_PATHS）
CREATE_WRITTEN_PATHS = NETWORK_WRITTEN_PATHS + (
    "etc/resolv.conf",
    "etc/hostname",
    "etc/hosts",
    "etc/shadow",
    "etc/ssh/sshd_config",
    "root/.ssh/authorized_keys",
)


def unprivileged_config_lines(owner, nesting=True):
    # The legacy cgns profile can deny mounts used by modern systemd's
    # generator sandbox (lxc/lxc#4402). Keep AppArmor confinement via
    # LXC's per-container generated profile.
    # allow_nesting：Docker/Podman 等嵌套容器需要；systemd 256+ 的服务沙箱（凭据、PrivateTmp 等）
    # 也要在容器里做挂载，不开时 journald 以 243/CREDENTIALS 退出、tmp.mount 等失败
    # （PVE 的无特权容器默认开 nesting）。无特权容器里容器 root 不是宿主 root，开 nesting 不会给宿主权限。
    return (
        f"lxc.idmap = u 0 {owner.uid} {owner.count}\n"
        f"lxc.idmap = g 0 {owner.gid} {owner.count}\n"
        "lxc.mount.auto = proc:rw sys:ro cgroup:rw\n"
        "lxc.apparmor.profile = generated\n"
        f"lxc.apparmor.allow_nesting = {1 if nesting else 0}\n"
    )


# ── 嵌套容器（Docker 兼容）开关 ──────────────────────────
# 只对无特权容器有意义：特权容器是 apparmor unconfined，不受 allow_nesting 约束。
NESTING_KEY = "lxc.apparmor.allow_nesting"
NESTING_INCLUDE = "/usr/share/lxc/config/nesting.conf"


def container_nesting_from_lines(lines):
    """返回 {"nesting": bool, "configurable": bool}。

    configurable=False 表示特权容器（没有 idmap 或 apparmor unconfined），始终视为可嵌套。"""
    vals = _parse_config_values(lines)
    unpriv = bool(vals.get("lxc.idmap") or vals.get("lxc.id_map"))
    profile = (vals.get("lxc.apparmor.profile") or [""])[-1]
    if not unpriv or profile == "unconfined":
        return {"nesting": True, "configurable": False}
    nest = (vals.get(NESTING_KEY) or ["0"])[-1].strip() == "1" or NESTING_INCLUDE in (vals.get("lxc.include") or [])
    return {"nesting": nest, "configurable": True}


def set_container_nesting(name, enabled):
    """把无特权容器的 lxc.apparmor.allow_nesting 改为 1/0。返回 (ok, 错误说明, 新状态)。"""
    config_path = get_container_config_path(name)
    try:
        with open(config_path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as e:
        return False, f"读取配置失败: {e}", None
    state = container_nesting_from_lines(lines)
    if not state["configurable"]:
        return False, "特权容器不受 AppArmor 嵌套限制，无需设置", state
    kept = []
    for line in lines:
        s = line.strip()
        key, sep, val = s.partition("=")
        if sep and key.strip() == NESTING_KEY:
            continue
        if sep and key.strip() == "lxc.include" and val.strip() == NESTING_INCLUDE:
            continue
        kept.append(line)
    if kept and not kept[-1].endswith("\n"):
        kept[-1] += "\n"
    kept.append(f"{NESTING_KEY} = {1 if enabled else 0}\n")
    tmp = config_path + ".fnlxc-tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(kept)
        os.replace(tmp, config_path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, f"写入配置失败: {e}", None
    logger.info("容器 %s 嵌套容器（Docker 兼容）: %s", name, "开启" if enabled else "关闭")
    return True, "", container_nesting_from_lines(kept)


def regenerate_ssh_host_keys(rootfs, owner):
    """删除模板自带的 SSH 主机密钥并重新生成（同 PVE）。

    同一模板建出的容器原本共用一套主机密钥；部分模板里私钥权限还是 0755，sshd 会拒绝启动。
    用宿主的 ssh-keygen -A -f <rootfs> 写入 rootfs/etc/ssh，再把属主改成容器 root。
    """
    ssh_dir = os.path.join(rootfs, "etc", "ssh")
    if not os.path.isdir(ssh_dir) or os.path.islink(ssh_dir):
        return False
    for f in glob.glob(os.path.join(ssh_dir, "ssh_host_*")):
        try:
            os.unlink(f)
        except OSError as e:
            logger.warning("删除模板主机密钥 %s 失败: %s", f, e)
    try:
        r = subprocess.run(["ssh-keygen", "-A", "-f", rootfs], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("生成 SSH 主机密钥失败: %s", e)
        return False
    if r.returncode != 0:
        logger.warning("生成 SSH 主机密钥失败: %s", (r.stderr or r.stdout).strip()[:300])
        return False
    for f in glob.glob(os.path.join(ssh_dir, "ssh_host_*")):
        try:
            owner.fix(f)
            # trimacl 卷上新建文件不按请求的权限位创建，必须显式 chmod
            os.chmod(f, 0o644 if f.endswith(".pub") else 0o600)
        except OSError as e:
            logger.warning("设置主机密钥 %s 属主失败: %s", f, e)
    return True


# 创建流程里由宿主写入 rootfs 的文件应有的权限位。fnOS 的 btrfs 卷以 trimacl 挂载，
# 新建文件忽略请求的权限位、继承上级目录，所以写完要显式 chmod。
WRITTEN_FILE_MODES = {
    "etc/resolv.conf": 0o644,
    "etc/hostname": 0o644,
    "etc/hosts": 0o644,
    "etc/network/interfaces": 0o644,
    "etc/network/interfaces.d/eth0": 0o644,
    "etc/netplan/01-netcfg.yaml": 0o600,
    "etc/ssh/sshd_config": 0o644,
    "etc/shadow": 0o640,
    "root/.ssh": 0o700,
    "root/.ssh/authorized_keys": 0o600,
}


def apply_written_modes(rootfs, rel_paths):
    """给宿主写入 rootfs 的文件设定权限位（不跟随符号链接，不存在的跳过）。"""
    for rel in rel_paths:
        parts = [p for p in rel.split("/") if p]
        # 先处理上级目录（如 root/.ssh），再处理文件本身
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            mode = WRITTEN_FILE_MODES.get(sub)
            if mode is None:
                continue
            path = os.path.join(rootfs, *parts[:i])
            if not os.path.lexists(path) or os.path.islink(path):
                break
            try:
                if stat.S_IMODE(os.lstat(path).st_mode) != mode:
                    os.chmod(path, mode)
            except OSError as e:
                logger.warning("设置 %s 权限失败: %s", path, e)


def _decompress_cmd(path):
    p = path.lower()
    if p.endswith((".tar.zst", ".tzst")):
        return ["zstd", "-dc", "--", path]
    if p.endswith((".tar.xz", ".txz")):
        return ["xz", "-dc", "--", path]
    if p.endswith((".tar.gz", ".tgz")):
        return ["gzip", "-dc", "--", path]
    if p.endswith((".tar.bz2", ".tbz2")):
        return ["bzip2", "-dc", "--", path]
    return None


def restore_template_modes(template_path, rootfs, timeout=600):
    """按模板记录的权限位逐个 chmod 解压出的文件和目录。

    fnOS 的 btrfs 卷以 trimacl 挂载：新建文件不按请求的权限位创建，而是继承上级目录。
    tar 以为权限已经对了就不再 chmod，于是 /root、SSH 私钥这类 0700/0600 的文件会变成 0755，
    之后在其中新建的文件也继承 0755、对所有用户可读。显式 chmod 在 trimacl 上是生效的。
    只改权限位，不改属主；跳过符号链接、硬链接和 /dev。返回 (ok, 修改的条目数)。
    """
    import tarfile
    root = os.path.realpath(rootfs)
    cmd = _decompress_cmd(template_path)
    proc = None
    changed = 0
    deadline = time.monotonic() + timeout
    try:
        if cmd:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            src = proc.stdout
        else:
            src = open(template_path, "rb")
        with src, tarfile.open(fileobj=src, mode="r|") as tar:
            for m in tar:
                if time.monotonic() > deadline:
                    raise TimeoutError("恢复模板权限超时")
                if not (m.isfile() or m.isdir()):
                    continue
                name = posixpath.normpath(m.name)
                if name == ".":
                    target = root
                elif name.startswith(("/", "../")) or name == ".." or name == "dev" or name.startswith("dev/"):
                    continue
                else:
                    target = os.path.join(root, name)
                # 路径中任何一级是符号链接都跳过，避免改到 rootfs 之外
                if os.path.realpath(target) != os.path.abspath(target):
                    continue
                try:
                    st = os.lstat(target)
                except FileNotFoundError:
                    continue
                want = m.mode & 0o7777
                if stat.S_IMODE(st.st_mode) != want:
                    os.chmod(target, want)
                    changed += 1
        if proc:
            proc.wait(timeout=60)
            if proc.returncode != 0:
                return False, changed
        return True, changed
    except Exception as e:
        logger.warning("恢复模板权限失败: %s", e)
        return False, changed
    finally:
        if proc and proc.poll() is None:
            proc.kill()


# ── 设备直通（核显 / TUN / FUSE）──────────────────────────
# 每个设备在 config 里是一行 cgroup 放行 + 一行 bind 挂载，前面加一行标记注释便于识别和删除。
# TUN、FUSE 在宿主上是 0666，容器里直接可用；核显渲染节点是 root:render 0660，
# 无特权容器要在宿主上给「容器内 render 组对应的宿主 gid」加一条 ACL（宿主原有权限不动）。
DEVICE_MARK = "# fnlxc-device:"
FIXED_DEVICES = {
    "tun": {"path": "/dev/net/tun", "target": "dev/net/tun", "label": "TUN（VPN / Clash TUN / Tailscale）"},
    "fuse": {"path": "/dev/fuse", "target": "dev/fuse", "label": "FUSE（rclone、sshfs 等用户态文件系统）"},
}
DRI_DIR = "/dev/dri"
RENDER_NODE_RE = re.compile(r"renderD\d{3}")


def _char_device(path):
    """返回 (major, minor, st)；不是字符设备返回 None。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISCHR(st.st_mode):
        return None
    return os.major(st.st_rdev), os.minor(st.st_rdev), st


def _read_sys(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


GPU_VENDORS = {"0x8086": "Intel", "0x1002": "AMD", "0x10de": "NVIDIA"}


def list_render_nodes():
    """宿主上的 GPU 渲染节点（/dev/dri/renderD*）。"""
    nodes = []
    try:
        names = sorted(os.listdir(DRI_DIR))
    except OSError:
        return nodes
    for n in names:
        if not RENDER_NODE_RE.fullmatch(n):
            continue
        dev = _char_device(posixpath.join(DRI_DIR, n))
        if not dev:
            continue
        major, minor, st = dev
        sysdev = f"/sys/class/drm/{n}/device"
        vendor = _read_sys(f"{sysdev}/vendor")
        try:
            group = __import__("grp").getgrgid(st.st_gid).gr_name
        except (KeyError, ImportError):
            group = str(st.st_gid)
        nodes.append({
            "node": n, "path": posixpath.join(DRI_DIR, n), "major": major, "minor": minor,
            "gid": st.st_gid, "group": group, "mode": oct(stat.S_IMODE(st.st_mode)),
            "driver": os.path.basename(os.path.realpath(f"{sysdev}/driver")) if os.path.exists(f"{sysdev}/driver") else "",
            "vendor": GPU_VENDORS.get(vendor, vendor),
            "pci": os.path.basename(os.path.realpath(sysdev)) if os.path.exists(sysdev) else "",
        })
    return nodes


def available_devices():
    """界面可选的设备：TUN / FUSE（宿主上存在才可选）和各个渲染节点。"""
    fixed = []
    for key, d in FIXED_DEVICES.items():
        dev = _char_device(d["path"])
        fixed.append({"key": key, "label": d["label"], "path": d["path"], "available": bool(dev),
                      "mode": oct(stat.S_IMODE(dev[2].st_mode)) if dev else ""})
    return {"fixed": fixed, "gpus": list_render_nodes(), "acl_tool": bool(shutil.which("setfacl"))}


def _device_spec(key):
    """key 为 tun / fuse / renderD128 …；返回 (路径, 容器内路径, major, minor)，宿主上不存在返回 None。"""
    if key in FIXED_DEVICES:
        path, target = FIXED_DEVICES[key]["path"], FIXED_DEVICES[key]["target"]
    elif RENDER_NODE_RE.fullmatch(key or ""):
        path, target = posixpath.join(DRI_DIR, key), f"dev/dri/{key}"
    else:
        return None
    dev = _char_device(path)
    if not dev:
        return None
    return path, target, dev[0], dev[1]


def device_config_lines(key):
    spec = _device_spec(key)
    if not spec:
        return None
    path, target, major, minor = spec
    return [
        f"{DEVICE_MARK} {key}\n",
        f"lxc.cgroup2.devices.allow = c {major}:{minor} rwm\n",
        f"lxc.mount.entry = {path} {target} none bind,optional,create=file\n",
    ]


def container_devices_from_lines(lines):
    """从 config 里读出已直通的设备：{"gpu": "renderD128" 或 "", "tun": bool, "fuse": bool}。"""
    keys = set()
    for line in lines:
        s = line.strip()
        if s.startswith(DEVICE_MARK):
            keys.add(s[len(DEVICE_MARK):].strip())
            continue
        key, sep, value = s.partition("=")
        if sep and key.strip() == "lxc.mount.entry":
            src = (value.split() or [""])[0]
            for k, d in FIXED_DEVICES.items():
                if src == d["path"]:
                    keys.add(k)
            m = re.fullmatch(r"/dev/dri/(renderD\d{3})", src)
            if m:
                keys.add(m.group(1))
    gpus = sorted(k for k in keys if RENDER_NODE_RE.fullmatch(k))
    return {"gpu": gpus[0] if gpus else "", "tun": "tun" in keys, "fuse": "fuse" in keys}


def container_devices(name):
    try:
        with open(get_container_config_path(name), encoding="utf-8") as f:
            return container_devices_from_lines(f.readlines())
    except OSError:
        return {"gpu": "", "tun": False, "fuse": False}


def _is_device_line(line, keys_paths):
    s = line.strip()
    if s.startswith(DEVICE_MARK):
        return True
    key, sep, value = s.partition("=")
    if not sep:
        return False
    key, value = key.strip(), value.strip()
    if key == "lxc.mount.entry":
        src = (value.split() or [""])[0]
        return src in keys_paths["paths"] or bool(re.fullmatch(r"/dev/dri/renderD\d{3}", src))
    if key in ("lxc.cgroup2.devices.allow", "lxc.cgroup.devices.allow"):
        return value in keys_paths["allows"]
    return False


def set_container_devices(name, wanted):
    """按 wanted（{"gpu": "renderD128"/"", "tun": bool, "fuse": bool}）重写 config 里的设备直通行。

    只增删本应用写的设备行，其他配置原样保留。返回 (ok, 错误说明, 新状态)。"""
    gpu = str(wanted.get("gpu") or "").strip()
    keys = [k for k in ("tun", "fuse") if wanted.get(k)]
    if gpu:
        if not RENDER_NODE_RE.fullmatch(gpu):
            return False, f"无效的渲染节点: {gpu}", None
        keys.append(gpu)
    new_block = []
    for k in keys:
        block = device_config_lines(k)
        if not block:
            return False, f"宿主上没有设备 {k}", None
        new_block += block
    config_path = get_container_config_path(name)
    try:
        with open(config_path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as e:
        return False, f"读取配置失败: {e}", None
    # 要删除的旧行：所有已知设备路径的挂载行和对应的 cgroup 放行行
    old = container_devices_from_lines(lines)
    old_keys = [k for k in ("tun", "fuse") if old[k]] + ([old["gpu"]] if old["gpu"] else [])
    paths, allows = set(d["path"] for d in FIXED_DEVICES.values()), set()
    for k in set(old_keys) | set(keys):
        spec = _device_spec(k)
        if spec:
            paths.add(spec[0])
            allows.add(f"c {spec[2]}:{spec[3]} rwm")
    kp = {"paths": paths, "allows": allows}
    kept = [l for l in lines if not _is_device_line(l, kp)]
    if kept and not kept[-1].endswith("\n"):
        kept[-1] += "\n"
    tmp = config_path + ".fnlxc-tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(kept + new_block)
        os.replace(tmp, config_path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, f"写入配置失败: {e}", None
    logger.info("容器 %s 设备直通: %s", name, keys or "无")
    return True, "", container_devices_from_lines(kept + new_block)


def container_group_gid(rootfs, names=("render", "video")):
    """读容器自己的 /etc/group，返回第一个存在的组的 (组名, gid)。"""
    path = os.path.join(rootfs, "etc", "group")
    if os.path.islink(path) or os.path.realpath(path) != os.path.abspath(path):
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            rows = [l.rstrip("\n").split(":") for l in f]
    except OSError:
        return None
    groups = {r[0]: r[2] for r in rows if len(r) >= 3}
    for n in names:
        if n in groups and groups[n].isdigit():
            return n, int(groups[n])
    return None


# POSIX ACL 的 xattr 二进制格式（linux/posix_acl_xattr.h）
_ACL_USER_OBJ, _ACL_USER, _ACL_GROUP_OBJ, _ACL_GROUP, _ACL_MASK, _ACL_OTHER = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20
_ACL_UNDEFINED_ID = 0xFFFFFFFF
_ACL_XATTR = "system.posix_acl_access"


def acl_with_group(raw, mode, gid, perm=6):
    """在现有 ACL（raw 为 xattr 内容，None 表示没有 ACL）里加/改一条组权限，返回新的 xattr 内容。"""
    import struct as _st
    entries = {}
    if raw:
        version, = _st.unpack_from("<I", raw, 0)
        if version != 2 or (len(raw) - 4) % 8:
            raise ValueError("无法识别的 ACL 格式")
        for off in range(4, len(raw), 8):
            tag, p, eid = _st.unpack_from("<HHI", raw, off)
            entries[(tag, eid)] = p
    else:
        entries[(_ACL_USER_OBJ, _ACL_UNDEFINED_ID)] = (mode >> 6) & 7
        entries[(_ACL_GROUP_OBJ, _ACL_UNDEFINED_ID)] = (mode >> 3) & 7
        entries[(_ACL_OTHER, _ACL_UNDEFINED_ID)] = mode & 7
    entries[(_ACL_GROUP, gid)] = perm
    mask = 0
    for (tag, _), p in entries.items():
        if tag in (_ACL_USER, _ACL_GROUP_OBJ, _ACL_GROUP):
            mask |= p
    entries[(_ACL_MASK, _ACL_UNDEFINED_ID)] = mask
    out = _st.pack("<I", 2)
    for (tag, eid) in sorted(entries):
        out += _st.pack("<HHI", tag, entries[(tag, eid)], eid)
    return out


def grant_device_group(path, gid):
    """给宿主设备节点追加一条组读写 ACL（不改属主和原有权限）。"""
    if not _char_device(path) or not os.path.realpath(path).startswith(DRI_DIR + "/"):
        return False, f"{path} 不是 {DRI_DIR} 下的设备"
    if shutil.which("setfacl"):
        r = subprocess.run(["setfacl", "-m", f"g:{gid}:rw", path], capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return True, ""
        logger.warning("setfacl 失败，改用 xattr: %s", r.stderr.strip())
    try:
        try:
            raw = os.getxattr(path, _ACL_XATTR)
        except OSError as e:
            if e.errno not in (errno.ENODATA, getattr(errno, "ENOATTR", errno.ENODATA)):
                raise
            raw = None
        os.setxattr(path, _ACL_XATTR, acl_with_group(raw, stat.S_IMODE(os.stat(path).st_mode), gid))
        return True, ""
    except (OSError, ValueError) as e:
        return False, f"设置 ACL 失败: {e}"


def apply_container_gpu_acl(name):
    """容器启用了核显时，给渲染节点加上该容器 render 组的访问权限。返回说明文字。"""
    gpu = container_devices(name).get("gpu")
    if not gpu:
        return ""
    path = posixpath.join(DRI_DIR, gpu)
    group = container_group_gid(get_container_rootfs(name))
    if not group:
        msg = f"容器 {name} 里没有 render/video 组，无法授权 {gpu}"
        logger.warning(msg)
        return msg
    owner = container_rootfs_owner(name)
    gname, cgid = group
    if owner.unprivileged and cgid >= owner.count:
        return f"容器内 {gname} 组 gid {cgid} 超出映射范围"
    host_gid = owner.gid + cgid if owner.unprivileged else cgid
    ok, err = grant_device_group(path, host_gid)
    if ok:
        logger.info("已授权容器 %s 的 %s 组（宿主 gid %s）访问 %s", name, gname, host_gid, path)
        return ""
    logger.warning("授权容器 %s 访问 %s 失败: %s", name, path, err)
    return err


def apply_all_gpu_acls():
    """后端启动时补齐所有启用核显的容器的 ACL（设备节点在宿主重启后会重建，ACL 随之丢失）。"""
    try:
        names = [n for n in os.listdir(LXC_PATH)
                 if not n.startswith(".") and os.path.isfile(os.path.join(LXC_PATH, n, "config"))]
    except OSError:
        return
    for n in names:
        try:
            apply_container_gpu_acl(n)
        except Exception as e:
            logger.warning("补齐容器 %s 的核显授权失败: %s", n, e)


def minimal_container_config(name, rootfs_path, owner):
    """克隆 / 从快照创建 / 从备份创建时写入的最简 config；无特权源容器保持无特权。"""
    text = (
        "lxc.include = /usr/share/lxc/config/common.conf\n"
        "lxc.arch = linux64\n"
        f"lxc.rootfs.path = dir:{rootfs_path}\n"
        f"lxc.uts.name = {name}\n"
    )
    if owner.unprivileged:
        return text + unprivileged_config_lines(owner)
    return text + "lxc.apparmor.profile = unconfined\nlxc.apparmor.allow_nesting = 1\n"


def _tar_compress_option(path):
    p = path.lower()
    if p.endswith((".tar.zst", ".tzst")):
        return ["--zstd"]
    if p.endswith((".tar.xz", ".txz")):
        return ["-J"]
    if p.endswith((".tar.gz", ".tgz")):
        return ["-z"]
    if p.endswith((".tar.bz2", ".tbz2")):
        return ["-j"]
    return []


def extract_template_unprivileged(template_path, rootfs, owner, timeout=600):
    """在容器的用户命名空间里解压模板（同 PVE 的做法）。

    tar 以「容器内 root」身份运行，文件属主自动落在映射段内，setuid/setgid 位和
    file capabilities 原样保留；不像 chown -R 那样把属主压成一个、并清掉特殊权限位。
    模板由本进程打开后从 stdin 传入，tar 的工作目录也由本进程先进入，因此不要求映射后的
    uid 能访问模板目录或 rootfs 的上级目录。/dev 下的设备节点交给 LXC 的 autodev 处理。
    """
    exe = shutil.which("lxc-usernsexec")
    if not exe:
        return False, "缺少 lxc-usernsexec（lxc 软件包自带），无法创建无特权容器"
    os.chown(rootfs, owner.uid, owner.gid)
    cmd = [
        exe, "-m", f"u:0:{owner.uid}:{owner.count}", "-m", f"g:0:{owner.gid}:{owner.count}", "--",
        "tar", "-x", "-p", "--numeric-owner", *_tar_compress_option(template_path),
        "--xattrs", "--xattrs-include=user.*", "--xattrs-include=security.capability",
        "--warning=no-xattr-write", "--anchored", "--exclude=./dev/*", "--exclude=dev/*",
        "-f", "-",
    ]
    with open(template_path, "rb") as src:
        r = subprocess.run(cmd, stdin=src, cwd=rootfs, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        return False, f"解压模板失败: {(r.stderr or r.stdout).strip()[-300:]}"
    return True, ""


def _net_params_from_body(body):
    """从请求体提取网络参数。默认 bridge（直连宿主网桥/OVS），不再默认 NAT。"""
    def _s(k):
        v = body.get(k)
        return v.strip() if isinstance(v, str) and v.strip() else None
    return {
        "network_type": (body.get("network_type") or "bridge"),
        "ipv4": _s("ipv4_address"),
        "gateway": _s("ipv4_gateway"),
        "ipv6": _s("ipv6_address"),
        "ipv6_gw": _s("ipv6_gateway"),
    }


def set_root_password(rootfs, password):
    """用 openssl passwd -6 生成 SHA-512 crypt，写入 rootfs 的 /etc/shadow。

    不依赖容器启动，也不依赖 python 的 crypt 模块（3.13 起已移除）。
    返回 (ok, msg)。
    """
    import subprocess, secrets, string
    shadow = os.path.join(rootfs, "etc", "shadow")
    if not os.path.isfile(shadow):
        return False, "/etc/shadow 不存在（模板可能不完整）"
    salt = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
    try:
        r = subprocess.run(["openssl", "passwd", "-6", "-salt", salt, password],
                           capture_output=True, text=True, timeout=10)
        if r.returncode != 0 or not r.stdout.strip():
            return False, f"openssl 生成密码失败: {r.stderr.strip()}"
        hashed = r.stdout.strip()
    except Exception as e:
        return False, f"生成密码异常: {e}"

    try:
        with open(shadow) as f:
            lines = f.readlines()
        out, found = [], False
        for line in lines:
            if line.startswith("root:"):
                parts = line.rstrip("\n").split(":")
                parts[1] = hashed
                out.append(":".join(parts) + "\n")
                found = True
            else:
                out.append(line)
        if not found:
            out.append(f"root:{hashed}:19000:0:99999:7:::\n")
        with open(shadow, "w") as f:
            f.writelines(out)
        os.chmod(shadow, 0o640)
    except Exception as e:
        return False, f"写入 shadow 失败: {e}"
    return True, "ok"


def set_ssh_authorized_keys(rootfs, pubkey):
    """把 SSH 公钥写进 rootfs 的 /root/.ssh/authorized_keys。"""
    try:
        d = os.path.join(rootfs, "root", ".ssh")
        os.makedirs(d, exist_ok=True)
        os.chmod(d, 0o700)
        f = os.path.join(d, "authorized_keys")
        key = pubkey.strip()
        if not key.endswith("\n"):
            key += "\n"
        with open(f, "w") as fh:
            fh.write(key)
        os.chmod(f, 0o600)
        return True, "ok"
    except Exception as e:
        return False, str(e)


def enable_root_ssh(rootfs):
    """如果模板带 sshd_config，允许 root 用密钥登录。"""
    cfg = os.path.join(rootfs, "etc", "ssh", "sshd_config")
    if not os.path.isfile(cfg):
        return False
    try:
        txt = open(cfg).read()
        lines = [l for l in txt.splitlines()
                 if not l.strip().startswith(("PermitRootLogin", "PasswordAuthentication"))]
        lines += ["PermitRootLogin yes", "PasswordAuthentication yes"]
        open(cfg, "w").write("\n".join(lines) + "\n")
        return True
    except Exception:
        return False


def write_container_network_config_by_type(name, network_type, ipv4=None, gateway=None,
                                           ipv6=None, ipv6_gw=None, mac=None,
                                           vlan=None, mtu=None):
    """根据 network_type (bridge/nat) 向容器 LXC config 写入 per-container 网络配置。

    静态地址（可选，PVE 式）：
      ipv4     形如 "192.168.1.100/24"
      gateway  形如 "192.168.1.1"
      ipv6     形如 "2001:db8:1::100/64"
      ipv6_gw  形如 "fe80::1"
    不传则走 DHCP（容器内自行获取）。
    """
    config_path = os.path.join(LXC_PATH, name, "config")
    if not os.path.isfile(config_path):
        logger.warning("write_network_by_type: 配置不存在 %s", config_path)
        return

    net_extra = ""
    import random
    if not mac:
        mac = "00:16:3e:{:02x}:{:02x}:{:02x}".format(
            random.randint(0, 255), random.randint(0, 255), random.randint(0, 255)
        )
    if network_type == "bridge":
        host_iface = get_primary_interface()
        if is_ovs_bridge(host_iface):
            # OVS 桥：LXC 原生支持 OVS（is_ovs_bridge 判 /sys/class/net/<br>/bridge
            # 是否存在），veth 建好后自动 ovs-vsctl add-port，停止时自动 del-port。
            # 不需要 hook、不需要重编 liblxc。
            net_type = "veth"
            net_link = host_iface
            logger.info("write_network_by_type: %s → OVS(veth, bridge=%s, mac=%s)", name, host_iface, mac)
        else:
            # 普通 Linux bridge：veth 挂上去，由 LXC 自己 attach。
            # 不用 macvlan —— 它无法与宿主直接通信，且不支持挂 OVS。
            net_type = "veth"
            net_link = host_iface
            logger.info("write_network_by_type: %s → bridge (veth, link=%s)", name, host_iface)
    else:
        # NAT (default)
        net_type = "veth"
        net_link = "lxcbr0"
        logger.info("write_network_by_type: %s → nat (veth, link=lxcbr0)", name)

    try:
        with open(config_path) as f:
            lines = f.readlines()
    except Exception as e:
        logger.warning("write_network_by_type: 读取失败 %s", e)
        return

    # Remove existing lxc.net.0.* lines
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("lxc.net.0."):
            continue
        new_lines.append(line)

    # Insert network block at appropriate position
    insert_idx = 0
    last_include_idx = -1
    for i, line in enumerate(new_lines):
        stripped = line.strip()
        if stripped.startswith("lxc.net."):
            break
        if stripped.startswith("lxc.include"):
            last_include_idx = i
        if stripped.startswith("lxc.start.") or stripped.startswith("lxc.tty.") or stripped.startswith("lxc.environment"):
            insert_idx = i
            break
        if stripped.startswith("lxc.apparmor") or stripped.startswith("lxc.mount") or stripped.startswith("lxc.cgroup"):
            insert_idx = i
            break
    if insert_idx == 0 and last_include_idx >= 0:
        insert_idx = last_include_idx + 1

    static_lines = ""
    if ipv4:
        static_lines += f"lxc.net.0.ipv4.address = {ipv4}\n"
    if gateway:
        static_lines += f"lxc.net.0.ipv4.gateway = {gateway}\n"
    if ipv6:
        static_lines += f"lxc.net.0.ipv6.address = {ipv6}\n"
    if ipv6_gw:
        static_lines += f"lxc.net.0.ipv6.gateway = {ipv6_gw}\n"

    if vlan:
        net_extra += f"lxc.net.0.vlan.id = {int(vlan)}\n"
    if mtu:
        net_extra += f"lxc.net.0.mtu = {int(mtu)}\n"

    net_conf = (
        f"lxc.net.0.type = {net_type}\n"
        f"lxc.net.0.link = {net_link}\n"
        f"lxc.net.0.hwaddr = {mac}\n"
        f"{net_extra}"
        f"lxc.net.0.flags = up\n"
        f"lxc.net.0.name = eth0\n"
        f"{static_lines}"
    )

    new_lines.insert(insert_idx, net_conf)

    try:
        with open(config_path, "w") as f:
            f.writelines(new_lines)
        logger.info("write_network_by_type: %s 网络配置已写入 (%s, link=%s)", name, net_type, net_link)
    except Exception as e:
        logger.warning("write_network_by_type: 写入失败 %s", e)


def ensure_lxc_symlink(name):
    """确保容器在 /var/lib/lxc/ 有符号链接（LXC 默认路径）"""
    default_path = "/var/lib/lxc"
    symlink_path = os.path.join(default_path, name)
    container_path = os.path.join(LXC_PATH, name)
    if os.path.islink(symlink_path):
        if os.readlink(symlink_path) == container_path:
            return
        os.remove(symlink_path)
    elif os.path.exists(symlink_path):
        return
    try:
        os.symlink(container_path, symlink_path)
        logger.info("已创建符号链接: %s -> %s", symlink_path, container_path)
    except Exception as e:
        logger.warning("创建符号链接失败: %s", e)


def register_existing_containers(default_root="/var/lib/lxc"):
    """把 LXC_PATH 下已有容器重新登记到 /var/lib/lxc（与 ensure_lxc_symlink 相同的符号链接）。

    /var/lib/lxc 在系统盘上：重装 fnOS 或切换 LXC_PATH 后链接会丢失，而容器数据仍在存储卷里，
    LXC 命令（不带 -P）和开机自启都找不到它们。这里只补“缺失”的链接：
    名称必须合法、目录里必须有 config，/var/lib/lxc 下已存在的同名文件/目录/链接一律不动。
    """
    if os.geteuid() != 0 or not os.path.isdir(LXC_PATH) or not os.path.isdir(default_root):
        return []
    added = []
    try:
        names = sorted(os.listdir(LXC_PATH))
    except OSError as e:
        logger.warning("扫描已有容器失败: %s", e)
        return added
    for name in names:
        container_dir = os.path.join(LXC_PATH, name)
        link = os.path.join(default_root, name)
        if (not validate_container_name(name) or os.path.islink(container_dir)
                or not os.path.isfile(os.path.join(container_dir, "config"))
                or os.path.lexists(link)):
            continue
        try:
            os.symlink(container_dir, link)
            added.append(name)
        except OSError as e:
            logger.warning("登记容器 %s 失败: %s", name, e)
    if added:
        logger.info("已重新登记已有容器到 %s: %s", default_root, ", ".join(added))
    return added


def get_container_config_path(name):
    return os.path.join(LXC_PATH, name, "config")


def set_lxc_autostart(name, val):
    """设置 lxc.start.auto 到容器 config 文件，val=0 或 1，成功返回 True"""
    config_path = get_container_config_path(name)
    if not os.path.isfile(config_path):
        logger.warning("config 文件不存在: %s", config_path)
        return False
    try:
        with open(config_path) as f:
            lines = f.readlines()
        new_lines = []
        found = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("lxc.start.auto"):
                new_lines.append(f"lxc.start.auto = {int(val)}\n")
                found = True
            else:
                new_lines.append(line)
        if not found:
            new_lines.append(f"lxc.start.auto = {int(val)}\n")
        with open(config_path, "w") as f:
            f.writelines(new_lines)
        logger.info("lxc.start.auto = %s set for %s", val, name)
        return True
    except Exception as e:
        logger.warning("设置 lxc.start.auto 失败: %s", e)
        return False


def _after_create(name, network_type="bridge", ipv4=None, gateway=None,
                  ipv6=None, ipv6_gw=None):
    """容器创建/克隆/快照/恢复后的通用后处理（网络 + AppArmor + 自启动 + LXC 路径注册）"""
    # 确保 /var/lib/lxc/{name} 符号链接存在（LXC 默认路径）
    ensure_lxc_symlink(name)
    # 网络配置（per-container，基于 network_type + 可选静态地址）
    write_container_network_config_by_type(name, network_type, ipv4, gateway, ipv6, ipv6_gw)
    write_container_network_config(name)
    # AppArmor 修复
    config_path = get_container_config_path(name)
    try:
        lines = None
        if os.path.isfile(config_path):
            with open(config_path) as f:
                lines = f.readlines()
            if any(l.strip().startswith(("lxc.idmap", "lxc.id_map")) for l in lines):
                # 无特权容器保留自己的 AppArmor 配置（generated），不改成 unconfined
                lines = None
        if lines is not None:
            new_lines = []
            apparmor_set = False
            for line in lines:
                stripped = line.strip()
                if stripped.startswith("lxc.apparmor.profile"):
                    new_lines.append("lxc.apparmor.profile = unconfined\n")
                    apparmor_set = True
                else:
                    new_lines.append(line)
            if not apparmor_set:
                new_lines.append("lxc.apparmor.profile = unconfined\n")
            with open(config_path, "w") as f:
                f.writelines(new_lines)
    except Exception as e:
        logger.warning("修复 AppArmor 配置失败: %s", e)
    # 克隆/快照/备份恢复时，lxc.start.auto 随 config 文件隐式继承，无需额外处理
    # container_order metadata 不继承（新容器默认排序 0），符合预期


# ── Backup helpers ───────────────────────────────

def list_backups(name):
    """列出容器的备份文件"""
    settings = load_settings()
    backup_dir = os.path.join(settings["backup_path"], name)
    if not os.path.isdir(backup_dir):
        return []
    files = []
    for f in sorted(glob.glob(os.path.join(backup_dir, "*.zfs.xz"))):
        # 只列合法备份文件名的普通文件（符号链接、目录不列，后续恢复/删除接口也会拒绝）
        if not parse_backup_filename(os.path.basename(f)):
            continue
        try:
            st = os.lstat(f)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        files.append({
            "filename": os.path.basename(f),
            "size": st.st_size,
            "created_at": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(),
        })
    return files

def parse_backup_filename(filename):
    """从备份文件名解析信息。format: HH.MM.SS_YYYY-MM-DD_containername.zfs.xz
    整串匹配，且容器名部分必须是合法容器名（不含 / 等，可直接用作目录名）"""
    if not isinstance(filename, str):
        return None
    m = re.fullmatch(r"([\d.]+)_([\d-]+)_(.+)\.(?P<ext>zfs)\.xz", filename)
    if m and validate_container_name(m.group(3)):
        return {"time": m.group(1), "date": m.group(2), "container": m.group(3), "ext": m.group("ext")}
    return None


# ── 路径安全辅助 ─────────────────────────────────
# 用户给的文件名先过严格正则，拼到根目录后再 realpath 确认仍在根目录内；打开时尽量 O_NOFOLLOW，
# 符号链接与非普通文件一律拒绝。
SAFE_FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,254}")
TEMPLATE_FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,250}\.tar\.(?:xz|gz|zst)")
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def proxmox_template_url(tar_file, client_url=None):
    """模板下载地址 = PROXMOX_MIRROR + 校验过的文件名。返回 (url, err)。
    client_url 若提供必须与拼出的地址一致（兼容旧前端照传 tar_url），否则拒绝。"""
    if not isinstance(tar_file, str) or ".." in tar_file or not TEMPLATE_FILENAME_RE.fullmatch(tar_file):
        return None, "模板文件名格式无效"
    url = PROXMOX_MIRROR + tar_file
    if client_url not in (None, "") and client_url != url:
        return None, "下载地址必须来自内置模板镜像源"
    return url, None


def validate_mirror_url(url):
    """镜像源只允许 http/https + 主机名 + 普通路径（拒绝 file:// 等协议、凭据、查询串、空白与引号）。合格返回 None"""
    if not isinstance(url, str) or not re.fullmatch(
            r"https?://[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~%/+-]*)?", url):
        return "镜像源必须是 http:// 或 https:// 开头的地址（只含主机名与路径）"
    return None


def _is_within(path, root):
    path, root = os.path.normcase(path), os.path.normcase(root).rstrip("\\/")
    return path == root or path.startswith(root + os.sep)


def safe_file_under(root, *parts, must_exist=True, pattern=SAFE_FILENAME_RE):
    """root/<parts...> 的安全定位。返回 (path, http_status, err)：成功时 status=200、err=None。
    - 每段名字必须整串匹配 pattern（最后一段）/ SAFE_FILENAME_RE（中间段），且不含 ".."
    - realpath 后必须仍在 realpath(root) 之内（防符号链接逃逸）
    - must_exist：必须是普通文件（lstat，不跟随符号链接）；否则若已存在也必须是普通文件"""
    if not isinstance(root, str) or not root:
        return None, 500, "根目录未配置"
    for i, p in enumerate(parts):
        rx = pattern if i == len(parts) - 1 else SAFE_FILENAME_RE
        if not isinstance(p, str) or ".." in p or not rx.fullmatch(p):
            return None, 400, "文件名格式无效"
    path = os.path.join(root, *parts)
    if not _is_within(os.path.realpath(path), os.path.realpath(root)):
        return None, 400, "文件路径越出允许的目录"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if must_exist:
            return None, 404, "文件未找到"
        return path, 200, None
    except OSError as e:
        return None, 400, f"无法访问文件: {e}"
    if not stat.S_ISREG(st.st_mode):
        return None, 400, "目标不是普通文件（拒绝符号链接、目录等）"
    return path, 200, None


def open_nofollow(path, mode="rb"):
    """只读打开普通文件，不跟随最后一级符号链接（O_NOFOLLOW），打开后再 fstat 确认是普通文件"""
    fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "不是普通文件", path)
        return os.fdopen(fd, mode)
    except BaseException:
        os.close(fd)
        raise


def _resolve_host_path(p):
    """宿主路径规范化：必须是 / 开头的绝对路径；posixpath.normpath，在 Linux 上再 realpath 解析符号链接"""
    if not isinstance(p, str) or not p.startswith("/") or any(c in p for c in "\r\n\0"):
        return None
    norm = posixpath.normpath(p)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    if os.name == "posix":
        norm = os.path.realpath(norm)
    return norm


_VOL_DATA_RE = re.compile(r"/vol[0-9]+/[^/].*")
_VOL_APP_RE = re.compile(r"/vol[0-9]+/@[^/]*(?:/.*)?")


def is_vol_data_path(real):
    """位于某个存储空间数据区 /volN/<...> 之下（不等于 /volN 本身，不在 /volN/@app* 等系统目录下）"""
    return bool(real) and bool(_VOL_DATA_RE.fullmatch(real)) and not _VOL_APP_RE.fullmatch(real)


def storage_location_error(path, lxc_path, label):
    """自定义备份/模板路径的位置校验：realpath 后必须在 /volN/ 数据区下；不得是 /volN 根、/volN/@app*、
    /var/apps 下；不得是 LXC 容器路径本身或某个容器目录内部。合格返回 None。"""
    real = _resolve_host_path(path)
    if not real:
        return f"{label}必须是以 / 开头的绝对路径"
    if real == "/var/apps" or real.startswith("/var/apps/"):
        return f"{label}不能位于应用目录 /var/apps 下：{path}"
    if _VOL_APP_RE.fullmatch(real):
        return f"{label}不能位于存储空间的系统目录（/volN/@app* 等）下：{path}"
    if re.fullmatch(r"/vol[0-9]+", real):
        return f"{label}不能是存储空间根目录 {real}，请在其中选择一个文件夹"
    if not is_vol_data_path(real):
        return f"{label}必须位于存储空间（/vol1、/vol2 …）中的文件夹内：{path}"
    lxc_real = _resolve_host_path(lxc_path) if lxc_path else None
    if lxc_real:
        if real == lxc_real:
            return f"{label}不能与 LXC 容器路径相同：{path}"
        if real.startswith(lxc_real.rstrip("/") + "/"):
            first = real[len(lxc_real.rstrip("/")) + 1:].split("/", 1)[0]
            if first.startswith(".") or _looks_like_container_dir(os.path.join(lxc_path, first)):
                return f"{label}不能位于容器 {first} 的目录内：{path}"
    return None


def _looks_like_container_dir(cdir):
    return os.path.isfile(os.path.join(cdir, "config")) or os.path.isdir(os.path.join(cdir, "rootfs"))


def rotate_backups(name):
    """删除最旧的备份直到数量在 MAX_BACKUPS 以内。返回删除了几个文件。"""
    settings = load_settings()
    max_backups = int(settings.get("backup_max_per_container", "5"))
    backup_dir = os.path.join(settings.get("backup_path", "/vol1/1000/lxc/bak"), name)
    if not os.path.isdir(backup_dir):
        return 0
    backups = list_backups(name)  # 已按时间升序（最旧在前）
    if len(backups) <= max_backups:
        return 0
    excess = len(backups) - max_backups
    removed = 0
    for b in backups[:excess]:
        fpath = os.path.join(backup_dir, b["filename"])
        try:
            os.unlink(fpath)
            logger.info("Backup rotation: removed %s", fpath)
            removed += 1
        except Exception as e:
            logger.warning("Failed to remove old backup %s: %s", fpath, e)
    return removed


# ── 备份路径校验 / 统计 / 迁移 ─────────────────────

def default_backup_path(lxc_path):
    """由 lxc_path 推导的默认备份目录 <lxc_path>/bak（首次安装向导用的就是它）"""
    if not lxc_path:
        return ""
    return os.path.join(os.path.normpath(lxc_path), "bak")


def is_default_backup_path(backup_path, lxc_path):
    if not backup_path or not lxc_path:
        return False
    return os.path.normpath(backup_path) == default_backup_path(lxc_path)


def _check_existing_user_dir(path, label):
    """用户自定义目录必须已存在、是文件夹、可写；不帮用户创建。返回错误文本，合格返回 None"""
    real = os.path.realpath(path)
    if not os.path.exists(real):
        return (f"{label}不存在：{path}。请先在 fnOS 文件管理中创建该文件夹，"
                f"再填写它的完整路径（存储空间 N 对应 /volN，个人文件夹在 /volN/1000 下）")
    if not os.path.isdir(real):
        return f"{label}不是文件夹：{path}"
    if not os.access(real, os.W_OK | os.X_OK):
        return f"{label}不可写：{path}。请在文件管理中检查该文件夹的权限"
    return None


def check_existing_backup_dir(path):
    return _check_existing_user_dir(path, "备份路径")


def validate_backup_path_setting(backup_path, lxc_path):
    """保存设置时校验 backup_path：默认 <lxc_path>/bak 由应用自动创建，其余必须是已存在的可写目录"""
    if is_default_backup_path(backup_path, lxc_path):
        return None
    return storage_location_error(backup_path, lxc_path, "备份路径") or check_existing_backup_dir(backup_path)


def default_cache_dir(lxc_path):
    """由 lxc_path 推导的默认本地模板目录 <lxc_path>/template"""
    if not lxc_path:
        return ""
    return os.path.join(os.path.normpath(lxc_path), "template")


def is_default_cache_dir(cache_dir, lxc_path):
    if not cache_dir or not lxc_path:
        return False
    return os.path.normpath(cache_dir) == default_cache_dir(lxc_path)


def check_existing_cache_dir(path):
    return _check_existing_user_dir(path, "本地模板路径")


def validate_cache_dir_setting(cache_dir, lxc_path):
    """保存设置时校验 cache_dir：与 backup_path 同一套规则（默认 <lxc_path>/template 自动创建）"""
    if is_default_cache_dir(cache_dir, lxc_path):
        return None
    return storage_location_error(cache_dir, lxc_path, "本地模板路径") or check_existing_cache_dir(cache_dir)


def iter_backup_files(base):
    """只列出 <base>/<合法容器名>/<合法备份文件名> 的普通文件：(容器名, 文件名, 完整路径, 大小)。
    文件名里的容器名必须与所在目录一致（与恢复/删除接口的校验相同）；符号链接一律跳过。"""
    try:
        containers = sorted(os.listdir(base))
    except OSError:
        return
    for c in containers:
        if not validate_container_name(c):
            continue
        cdir = os.path.join(base, c)
        if os.path.islink(cdir) or not os.path.isdir(cdir):
            continue
        try:
            names = sorted(os.listdir(cdir))
        except OSError:
            continue
        for fn in names:
            parsed = parse_backup_filename(fn)
            if not parsed or parsed.get("container") != c:
                continue
            fp = os.path.join(cdir, fn)
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            yield c, fn, fp, st.st_size


def backup_summary(path):
    """统计目录下符合备份格式的文件数与总大小"""
    exists = os.path.isdir(path)
    count = size = 0
    containers = set()
    if exists:
        for c, _fn, _fp, sz in iter_backup_files(path):
            count += 1
            size += sz
            containers.add(c)
    return {"path": path, "exists": exists, "count": count, "size": size, "containers": len(containers)}


def _paths_nested(a, b):
    a = os.path.realpath(a).rstrip(os.sep) + os.sep
    b = os.path.realpath(b).rstrip(os.sep) + os.sep
    return a.startswith(b) or b.startswith(a)


_MIGRATE_CHUNK = 4 << 20


def _copy_backup_file(src, dst, on_bytes=None):
    """跨文件系统复制：写同目录 <dst>.tmp → fsync → 比对大小 → os.replace 成正式文件名。失败时清掉临时文件。"""
    tmp = dst + ".tmp"
    st = os.stat(src)
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while True:
                buf = fi.read(_MIGRATE_CHUNK)
                if not buf:
                    break
                fo.write(buf)
                if on_bytes:
                    on_bytes(len(buf))
            fo.flush()
            os.fsync(fo.fileno())
        got, want = os.path.getsize(tmp), os.path.getsize(src)
        if got != want:
            raise OSError(f"复制后大小不一致（源 {want} 字节，目标 {got} 字节）")
        # 保留修改时间：备份列表按 mtime 显示创建时间
        os.utime(tmp, (st.st_atime, st.st_mtime))
        if os.path.lexists(dst):
            raise FileExistsError("目标已存在同名文件")
        os.replace(tmp, dst)
    except BaseException:
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise
    if os.name == "posix":
        try:
            fd = os.open(os.path.dirname(dst) or ".", os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass


def _same_backup_copy(sp, tp):
    """续传判定：目标是普通文件，且大小、修改时间与源一致（_copy_backup_file 在 replace 前已 fsync 并保留 mtime），
    说明上次迁移已完整复制、只是没来得及删源。"""
    try:
        s, t = os.stat(sp), os.lstat(tp)
    except OSError:
        return False
    return stat.S_ISREG(t.st_mode) and s.st_size == t.st_size and abs(s.st_mtime - t.st_mtime) < 1.0


def migrate_backups(src, dst, progress=None, resume=False):
    """把 src/<容器名>/<备份文件> 移到 dst/<容器名>/ 下。
    同一文件系统 os.rename；跨文件系统复制+校验后删源。单个文件失败保留源文件并继续。
    源容器子目录只在变空后 rmdir；从不删除 src 本身。progress(task_dict) 在进度变化时回调。
    resume=True（续传被中断的迁移）时，目标已有大小与修改时间一致的同名文件视为上次已复制完成，直接删源。"""
    files = list(iter_backup_files(src))
    task = {
        "total": len(files), "done": 0, "moved": 0,
        "total_bytes": sum(f[3] for f in files), "done_bytes": 0,
        "current": "", "skipped": [], "failed": [],
    }
    last = [0.0]

    def report(force=False):
        if not progress:
            return
        now = time.time()
        if force or now - last[0] >= 0.5:
            last[0] = now
            progress(task)

    report(True)
    for c, fn, sp, size in files:
        rel = f"{c}/{fn}"
        task["current"] = rel
        base_bytes = task["done_bytes"]
        report(True)
        tdir = os.path.join(dst, c)
        tp = os.path.join(tdir, fn)
        try:
            os.makedirs(tdir, exist_ok=True)
            if os.path.islink(tdir) or not _is_within(os.path.realpath(tdir), os.path.realpath(dst)):
                raise OSError(f"目标子目录 {tdir} 是符号链接或越出新备份路径，已拒绝写入")
            if resume and os.path.lexists(tp) and _same_backup_copy(sp, tp):
                try:
                    os.unlink(sp)
                except OSError as ue:
                    raise OSError(f"新路径已有完整副本，但删除旧文件失败: {ue}")
                task["moved"] += 1
                logger.info("续传迁移：目标已有完整副本，删除旧文件 %s", sp)
            elif os.path.lexists(tp):
                task["skipped"].append({"file": rel, "reason": "目标已存在同名文件"})
                logger.info("迁移备份跳过（目标已存在）: %s", tp)
            else:
                try:
                    os.rename(sp, tp)
                except OSError as e:
                    if e.errno != errno.EXDEV:
                        raise
                    def _on_bytes(n):
                        task["done_bytes"] += n
                        report()
                    _copy_backup_file(sp, tp, _on_bytes)
                    try:
                        os.unlink(sp)
                    except OSError as ue:
                        raise OSError(f"已复制到新路径，但删除旧文件失败: {ue}")
                task["moved"] += 1
                logger.info("迁移备份: %s → %s", sp, tp)
        except Exception as e:
            task["failed"].append({"file": rel, "reason": str(e)})
            logger.warning("迁移备份失败 %s: %s", sp, e)
        task["done"] += 1
        task["done_bytes"] = base_bytes + size
        report(True)

    # 只删变空的源容器子目录；含其他文件的目录与 src 本身都不动
    for c in sorted({f[0] for f in files}):
        cdir = os.path.join(src, c)
        try:
            if os.path.isdir(cdir) and not os.path.islink(cdir) and not os.listdir(cdir):
                os.rmdir(cdir)
        except OSError as e:
            logger.info("保留源备份目录 %s: %s", cdir, e)
    task["current"] = ""
    report(True)
    return task


_backup_migrate_lock = threading.Lock()
_backup_migrate_running = False
MIGRATE_TASK = ("migrate", "backups")
BACKUP_MIGRATING_MSG = "正在迁移备份文件，请等待迁移完成后再创建、删除备份或从备份恢复"


def backup_migration_running():
    return _backup_migrate_running


def _backup_migrate_runner(src, dst, started_at, resume=False):
    global _backup_migrate_running
    base = {"status": "running", "from": src, "to": dst, "started_at": started_at, "resumed": bool(resume),
            "msg": "正在继续上次未完成的迁移..." if resume else "正在迁移备份..."}
    try:
        def _progress(t):
            _save_task(*MIGRATE_TASK, {**base, **t})
        result = migrate_backups(src, dst, _progress, resume=resume)
        n_ok, n_skip, n_fail = result["moved"], len(result["skipped"]), len(result["failed"])
        msg = f"迁移完成：成功 {n_ok}，跳过 {n_skip}，失败 {n_fail}"
        _save_task(*MIGRATE_TASK, {**base, **result, "status": "done" if not n_fail else "error",
                                   "msg": msg, "finished_at": int(time.time())})
        logger.info("备份迁移 %s → %s: %s", src, dst, msg)
    except Exception as e:
        logger.exception("备份迁移线程异常: %s", e)
        _save_task(*MIGRATE_TASK, {**base, "status": "error", "msg": f"迁移异常: {e}",
                                   "finished_at": int(time.time())})
    finally:
        with _backup_migrate_lock:
            _backup_migrate_running = False


def start_backup_migration(src, dst, current_backup_path=None, run_async=True):
    """启动备份迁移。返回 (ok, http_status, msg)。"""
    global _backup_migrate_running
    for label, p in (("旧备份路径", src), ("新备份路径", dst)):
        if not isinstance(p, str) or not os.path.isabs(p) or any(ch in p for ch in "\r\n\0"):
            return False, 400, f"{label}必须是有效的绝对路径"
    src, dst = os.path.normpath(src), os.path.normpath(dst)
    if current_backup_path is not None and dst != os.path.normpath(current_backup_path):
        return False, 400, "目标必须是当前设置的备份路径，请先保存设置"
    if not os.path.isdir(src):
        return False, 400, f"旧备份路径不存在或不是文件夹：{src}"
    err = check_existing_backup_dir(dst)
    if err:
        return False, 400, err
    if os.path.realpath(src) == os.path.realpath(dst):
        return False, 400, "新旧备份路径相同，无需迁移"
    if _paths_nested(src, dst):
        return False, 400, "新旧备份路径不能互相包含"
    with _backup_migrate_lock:
        if _backup_migrate_running:
            return False, 409, "已有备份迁移任务在进行中"
        _backup_migrate_running = True
    try:
        with backup_tasks_lock:
            busy_backup = [n for n, t in backup_tasks.items() if t.get("status") == "running"
                           and not (t.get("proc") and t["proc"].poll() is not None)]
        if busy_backup:
            raise _MigrateBusy(f"容器 {', '.join(sorted(busy_backup))} 正在备份，请等待完成后再迁移")
        busy_restore = [n for n, t in list_container_tasks().items() if t.get("status") == "running"]
        if busy_restore:
            raise _MigrateBusy(f"容器 {', '.join(sorted(busy_restore))} 正在从备份恢复，请等待完成后再迁移")
        started_at = int(time.time())
        # 上次同一来源的迁移被中断 → 本次按续传处理（目标已有完整副本的直接删源）
        prev = _load_task(*MIGRATE_TASK)
        resume = (isinstance(prev, dict) and prev.get("status") == "interrupted"
                  and isinstance(prev.get("from"), str) and os.path.normpath(prev["from"]) == src)
        # 先同步写一次 running，免得前端第一次轮询读到上一次的结果
        _save_task(*MIGRATE_TASK, {"status": "running", "from": src, "to": dst, "started_at": started_at,
                                   "resumed": resume, "msg": "正在准备迁移...", "total": 0, "done": 0, "moved": 0,
                                   "total_bytes": 0, "done_bytes": 0, "current": "", "skipped": [], "failed": []})
        if run_async:
            threading.Thread(target=_backup_migrate_runner, args=(src, dst, started_at, resume),
                             daemon=True, name="backup-migrate").start()
        else:
            _backup_migrate_runner(src, dst, started_at, resume)
    except _MigrateBusy as e:
        with _backup_migrate_lock:
            _backup_migrate_running = False
        return False, 409, str(e)
    except Exception:
        with _backup_migrate_lock:
            _backup_migrate_running = False
        raise
    return True, 202, "备份迁移已开始"


class _MigrateBusy(Exception):
    pass


def backup_migration_progress():
    task = _load_task(*MIGRATE_TASK)
    if not task:
        return {"status": "idle", "msg": "没有迁移任务", "running": _backup_migrate_running}
    if task.get("status") == "running" and not _backup_migrate_running:
        # 正常情况下启动时 mark_interrupted_backup_migration 已改写；这里兜底只改返回值
        task["status"] = "interrupted"
        task["msg"] = INTERRUPTED_MIGRATE_MSG
    if task.get("status") == "interrupted":
        src = task.get("from")
        task["remaining"] = backup_summary(src)["count"] if isinstance(src, str) and os.path.isabs(src) else 0
        task["current_backup_path"] = load_settings().get("backup_path", "")
    task["running"] = _backup_migrate_running
    return task


INTERRUPTED_MIGRATE_MSG = "后端在迁移过程中重启，迁移被中断：未迁移的文件仍留在旧路径，可在设置页继续迁移"


def cleanup_migration_tmp(base):
    """删除迁移残留的临时文件：只删 <base>/<合法容器名>/<合法备份文件名>.tmp 这种精确模式的普通文件
    （备份文件名里的容器名必须与目录一致；符号链接、目录、其他文件一律不动）。返回删掉的相对路径列表。"""
    removed = []
    if not isinstance(base, str) or not os.path.isabs(base) or os.path.islink(base) or not os.path.isdir(base):
        return removed
    try:
        containers = sorted(os.listdir(base))
    except OSError:
        return removed
    for c in containers:
        if not validate_container_name(c):
            continue
        cdir = os.path.join(base, c)
        if os.path.islink(cdir) or not os.path.isdir(cdir):
            continue
        try:
            names = sorted(os.listdir(cdir))
        except OSError:
            continue
        for fn in names:
            if not fn.endswith(".tmp"):
                continue
            parsed = parse_backup_filename(fn[:-len(".tmp")])
            if not parsed or parsed.get("container") != c:
                continue
            fp = os.path.join(cdir, fn)
            try:
                if not stat.S_ISREG(os.lstat(fp).st_mode):
                    continue
                os.unlink(fp)
                removed.append(f"{c}/{fn}")
                logger.info("清理迁移残留临时文件: %s", fp)
            except OSError as e:
                logger.warning("清理迁移临时文件失败 %s: %s", fp, e)
    return removed


def mark_interrupted_backup_migration():
    """服务启动时：上次还在 running 的备份迁移已随进程中断 → 标记 interrupted（保留 from/to 与已完成/失败信息），
    并清理目标路径下迁移产生的 .tmp 残留。返回改写后的任务，没有中断任务返回 None。"""
    task = _load_task(*MIGRATE_TASK)
    if not isinstance(task, dict) or task.get("status") != "running" or _backup_migrate_running:
        return None
    cleaned = cleanup_migration_tmp(task.get("to"))
    task.update({"status": "interrupted", "msg": INTERRUPTED_MIGRATE_MSG, "current": "",
                 "interrupted_at": int(time.time()), "cleaned_tmp": cleaned})
    _save_task(*MIGRATE_TASK, task)
    logger.warning("上次备份迁移被中断: %s → %s（已完成 %s/%s），清理临时文件 %d 个",
                   task.get("from"), task.get("to"), task.get("done", 0), task.get("total", 0), len(cleaned))
    return task


def dismiss_backup_migration():
    """忽略（清除）已结束的迁移记录。返回 (ok, http_status, msg)；迁移进行中拒绝。"""
    if _backup_migrate_running:
        return False, 409, "备份迁移仍在进行中"
    task = _load_task(*MIGRATE_TASK)
    if not task:
        return True, 200, "没有迁移记录"
    if task.get("status") == "running":
        mark_interrupted_backup_migration()
    _delete_task(*MIGRATE_TASK)
    logger.info("已清除备份迁移记录: %s → %s（状态 %s）", task.get("from"), task.get("to"), task.get("status"))
    return True, 200, "已清除迁移记录"


# btrfs receive 的 stderr 中可以容忍的行：
#   fnOS 备份流带私有扩展属性 system.trim_acl，当前内核写入报 Invalid argument（-E 0 让 receive 继续）
#   "At subvol xxx" 是正常的进度输出
_RECEIVE_TOLERATED_RES = (re.compile(r"lsetxattr .* system\.trim_acl="), re.compile(r"^At subvol "))
_TRIM_ACL_RE = _RECEIVE_TOLERATED_RES[0]


# xz 正常读完之后，btrfs receive 写完剩余数据的最长等待（秒）
_RECEIVE_FINISH_GRACE = 600


def _restore_timeout(total_size):
    """解压 + receive 的总超时（秒）：至少 1 小时，按 2MB/s 的压缩数据速率放宽"""
    return max(3600, int(total_size // (2 * 1024 * 1024)))


def _container_running(name):
    r = run_lxc("info", ["-n", name, "-s"], timeout=10)
    return r.get("code") == 0 and "running" in (r.get("stdout") or "").lower()


# ── 停止容器（正常关机 → 强制结束 → cgroup.kill 兜底）──────────────
# 容器里执行 reboot / 关机时，若有进程卡在内核里（D 状态：GPU 驱动、FUSE、网络存储等），
# 容器 init 已退出、但 PID 命名空间还活着：lxc-attach 报 “Cannot allocate memory”，
# lxc-stop 一直等不到结束。cgroup v2 的 cgroup.kill 会向整棵 cgroup 里的所有进程发 SIGKILL。
CGROUP_ROOT = "/sys/fs/cgroup"


def container_cgroup_dir(name):
    return os.path.join(CGROUP_ROOT, f"lxc.payload.{name}")


def container_cgroup_pids(name):
    """容器 payload cgroup（含子 cgroup）里的全部 PID。"""
    pids = []
    root = container_cgroup_dir(name)
    for dirpath, _dirs, files in os.walk(root):
        if "cgroup.procs" not in files:
            continue
        try:
            with open(os.path.join(dirpath, "cgroup.procs")) as f:
                pids += [int(x) for x in f.read().split() if x.isdigit()]
        except OSError:
            continue
    return sorted(set(pids))


def describe_pids(pids, limit=40):
    """[{pid, state, comm, wchan}]：用于日志和界面上说明哪些进程卡住了。"""
    out = []
    for pid in pids[:limit]:
        st = _read_sys(f"/proc/{pid}/stat")
        m = re.match(r"\d+ \((.*)\) (\S)", st)
        out.append({"pid": pid, "comm": m.group(1) if m else "?", "state": m.group(2) if m else "?",
                    "wchan": _read_sys(f"/proc/{pid}/wchan") or ""})
    return out


def _format_procs(procs):
    return ", ".join(f"{p['pid']}:{p['comm']}[{p['state']}{(' ' + p['wchan']) if p['wchan'] and p['wchan'] != '0' else ''}]"
                     for p in procs) or "（无进程）"


def container_init_gone(name):
    """容器仍报告 RUNNING，但它的 init（lxc-info 给出的 PID）已经不在或成了僵尸。"""
    r = run_lxc("info", ["-n", name, "-p", "-H"], timeout=10)
    pid = (r.get("stdout") or "").strip()
    if r.get("code") != 0 or not pid.isdigit():
        return False
    st = _read_sys(f"/proc/{pid}/stat")
    if not st:
        return True
    m = re.match(r"\d+ \(.*\) (\S)", st)
    return bool(m and m.group(1) in ("Z", "X"))


def cgroup_kill_container(name, wait=15):
    """向容器整棵 cgroup 发 SIGKILL，等待进程退出。返回 (全部退出, 剩余进程描述)。"""
    kill_file = os.path.join(container_cgroup_dir(name), "cgroup.kill")
    if not os.path.exists(kill_file):
        pids = container_cgroup_pids(name)
        for pid in pids:                      # 老内核没有 cgroup.kill：逐个 SIGKILL
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    else:
        try:
            with open(kill_file, "w") as f:
                f.write("1")
        except OSError as e:
            logger.warning("容器 %s 写 cgroup.kill 失败: %s", name, e)
    deadline = time.time() + wait
    while time.time() < deadline:
        if not container_cgroup_pids(name):
            return True, []
        time.sleep(0.5)
    left = describe_pids(container_cgroup_pids(name))
    return not left, left


def stop_container(name, timeout=180, force=False):
    """停止容器。返回 (ok, 说明)。

    1. 正常关机：lxc-stop -t <timeout>（容器里 init 收到关机信号，超时后 lxc 自己强杀）
    2. 仍在运行：cgroup.kill 杀掉容器里所有进程，再 lxc-stop -k 让 lxc 收尾
    force=True 直接从第 2 步开始；容器 init 已经退出（容器里执行过 reboot/关机但没结束干净）时也直接强制。"""
    if not force and container_init_gone(name):
        logger.warning("容器 %s 的 init 已退出但容器未结束，直接强制停止；当前进程: %s", name,
                       _format_procs(describe_pids(container_cgroup_pids(name))))
        force = True
    if not force:
        r = run_lxc("stop", ["-n", name, "-t", str(timeout)], timeout=timeout + 20)
        if not _container_running(name):
            return True, "已停止"
        logger.warning("容器 %s 正常停止失败（%s），改为强制结束；当前进程: %s", name,
                       (r.get("stderr") or "").strip()[-300:] or r.get("code"),
                       _format_procs(describe_pids(container_cgroup_pids(name))))
    else:
        r = run_lxc("stop", ["-k", "-n", name], timeout=15)
        if r.get("code") == 0 and not _container_running(name):
            return True, "已强制停止"
    all_gone, left = cgroup_kill_container(name)
    r = run_lxc("stop", ["-k", "-n", name], timeout=20)
    if not _container_running(name):
        logger.info("容器 %s 已通过 cgroup.kill 强制停止", name)
        return True, "已强制停止（容器里有进程不响应关机，已全部结束）"
    if left:
        detail = _format_procs(left)
        logger.error("容器 %s 强制停止失败，仍有进程无法结束: %s", name, detail)
        return False, (f"有进程卡在内核里无法结束（状态 D 表示在等待驱动或存储），通常只能重启宿主解决：{detail}")
    logger.error("容器 %s 进程已全部结束，但 lxc 仍报告运行中: %s", name, (r.get("stderr") or "").strip()[-300:])
    return False, "容器进程已全部结束，但 LXC 仍报告运行中：" + ((r.get("stderr") or "").strip()[-300:] or "请稍后刷新")


def _delete_path_with_subvols(path):
    """删除目录：其中的 btrfs 子卷（rootfs / 快照 / receive 临时子卷）先 subvolume delete，再 rmtree。
    只做文件系统操作，绝不调用 lxc-destroy。返回目录是否已不存在。"""
    if not path or not os.path.lexists(path):
        return True
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
        return True
    subvols = []
    for sub in (SNAP_DIRNAME, ".restore_tmp"):
        d = os.path.join(path, sub)
        if os.path.isdir(d) and not os.path.islink(d):
            subvols += [os.path.join(d, e) for e in os.listdir(d)]
    subvols.append(os.path.join(path, "rootfs"))
    for sp in subvols:
        subvol_delete_recursive(sp)
    shutil.rmtree(path, ignore_errors=True)
    return not os.path.lexists(path)


def _btrfs_receive_backup(backup_path, staging, total_size=0, on_read=None):
    """xz -dc <backup> | btrfs receive -E 0 <staging>，返回 (子卷路径, 是否只读)；失败抛异常。

    - 不再单独 unxz -t 预检（大文件会超时），解压管道本身的返回码就能发现损坏
    - -E 0：遇到错误不中止；stderr 收集到临时文件，结束后逐行检查，只容忍 system.trim_acl 与 "At subvol"
    - 成功判据：xz rc=0（流被完整读完）且无意外错误行；有被容忍错误时忽略 receive rc（会是 1），
      此时子卷保持 ro=false；完全无错误时子卷为 ro=true
    on_read(bytes_read)：解压阶段按已读压缩字节回调（用于估算进度）
    """
    deadline = time.monotonic() + _restore_timeout(total_size)
    with open_nofollow(backup_path, "rb") as f_in, tempfile.TemporaryFile() as xz_err, \
            tempfile.TemporaryFile() as recv_err:
        logger.info("btrfs 恢复: xz -dc %s | btrfs receive -E 0 %s", backup_path, staging)
        xz_proc = subprocess.Popen(["xz", "-dc"], stdin=f_in, stdout=subprocess.PIPE, stderr=xz_err)
        recv_proc = None
        try:
            recv_proc = subprocess.Popen(
                [BTRFS_BIN, "receive", "-E", "0", staging],
                stdin=xz_proc.stdout, stdout=subprocess.DEVNULL, stderr=recv_err
            )
            xz_proc.stdout.close()
            # 真机：备份文件截断时 xz 报错退出，而 receive -E 0 在流不完整时会原地空转、永不退出。
            # 所以同时盯住 xz：xz 失败就立刻结束 receive；xz 正常结束后 receive 只给有限的收尾时间。
            receive_grace_deadline = None
            while True:
                try:
                    recv_proc.wait(timeout=5)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() > deadline:
                        raise
                    xz_rc = xz_proc.poll()
                    if xz_rc is not None and xz_rc != 0:
                        recv_proc.kill()
                        recv_proc.wait(timeout=10)
                        break
                    if xz_rc == 0:
                        if receive_grace_deadline is None:
                            receive_grace_deadline = time.monotonic() + _RECEIVE_FINISH_GRACE
                        elif time.monotonic() > receive_grace_deadline:
                            raise RuntimeError("解压已完成，但 btrfs receive 未能结束（已终止）")
                    if on_read and total_size:
                        try:
                            # xz 继承了同一个打开文件描述，偏移量共享
                            on_read(os.lseek(f_in.fileno(), 0, os.SEEK_CUR))
                        except Exception:
                            pass
            xz_proc.wait(timeout=60)
        except BaseException:
            for p in (recv_proc, xz_proc):
                if p is None:
                    continue
                try:
                    p.kill()
                    p.wait(timeout=10)
                except Exception:
                    pass
            raise
        xz_err.seek(0)
        recv_err.seek(0)
        xz_msg = xz_err.read().decode(errors="replace").strip()
        recv_lines = recv_err.read().decode(errors="replace").splitlines()

    trim_acl = sum(1 for line in recv_lines if _TRIM_ACL_RE.search(line))
    other = [line for line in recv_lines
             if line.strip() and not any(r.search(line) for r in _RECEIVE_TOLERATED_RES)]
    logger.info("btrfs receive 结束: xz rc=%s receive rc=%s stderr %d 行（system.trim_acl %d，其他 %d）",
                xz_proc.returncode, recv_proc.returncode, len(recv_lines), trim_acl, len(other))
    if xz_proc.returncode != 0:
        raise RuntimeError(f"备份文件解压失败（xz rc={xz_proc.returncode}，文件可能已损坏）: {xz_msg[:200]}")
    if other:
        logger.error("btrfs receive 出现意外错误:\n%s", "\n".join(other[:20]))
        raise RuntimeError(f"btrfs receive 失败: {' | '.join(other[:3])[:300]}")
    # 出现过被容忍的 trim_acl 错误时 receive 返回 rc=1 属正常（真机：xz rc=0、receive rc=1）；
    # 没有任何被容忍的错误却返回非零，则视为失败
    if recv_proc.returncode != 0 and trim_acl == 0:
        raise RuntimeError(f"btrfs receive 失败（rc={recv_proc.returncode}）")
    entries = os.listdir(staging)
    if len(entries) != 1 or not os.path.isdir(os.path.join(staging, entries[0])):
        raise RuntimeError(f"恢复产出异常（{len(entries)} 个条目）")
    received = os.path.join(staging, entries[0])
    # 完整性以「xz 把流完整解压完（rc=0）+ 无意外错误行」为准，不以 ro 判断：
    # 有被容忍的错误时 receive 不执行最后的“设只读 + 写 Received UUID”，子卷保持 ro=false
    rc, out, err = btrfs_run(["property", "get", "-ts", received, "ro"], timeout=30)
    ro = out.strip()
    if rc != 0 or ro not in ("ro=true", "ro=false"):
        raise RuntimeError(f"无法读取恢复子卷属性: {(err or out).strip()[:200]}")
    return received, ro == "ro=true"


def _write_restored_config(container_dir, work_dir, name):
    """恢复已有容器：沿用原 config（网络、内存限制、自启等），只把 rootfs 固定为 dir:<LXC_PATH>/<name>/rootfs；
    原目录顶层的其他普通文件（如 fstab）一并复制。"""
    orig = os.path.join(container_dir, "config")
    if not os.path.isfile(orig):
        raise RuntimeError("原容器缺少 config 文件，已中止（原容器未改动）")
    for entry in os.listdir(container_dir):
        src = os.path.join(container_dir, entry)
        if entry != "config" and os.path.isfile(src) and not os.path.islink(src):
            shutil.copy2(src, os.path.join(work_dir, entry))
    rootfs_line = f"lxc.rootfs.path = dir:{os.path.join(LXC_PATH, name, 'rootfs')}\n"
    with open(orig) as f:
        lines = f.readlines()
    out, found = [], False
    for line in lines:
        if line.strip().startswith("lxc.rootfs.path"):
            if not found:
                out.append(rootfs_line)
            found = True
        else:
            out.append(line)
    if not found:
        out.append(rootfs_line)
    with open(os.path.join(work_dir, "config"), "w") as f:
        f.writelines(out)


def restore_zfs_backup(backup_path, newname, task_key=None, on_progress=None, task_mode="restore", result=None):
    """从 .zfs.xz 备份恢复容器（btrfs：xz -dc | btrfs receive）。

    流程（任何一步失败都不动原容器 / 把原容器原样放回）：
      1. receive 到临时目录 {LXC_PATH}/.restore-{name}-{ts}/.restore_tmp 并校验完整
      2. 子卷可写（ro=false）直接作为 rootfs；只读（ro=true）则 snapshot 出可写 rootfs 再删除只读子卷
      3. config：已有容器沿用原 config；新容器生成最简 config（网络由调用方 _after_create 处理）
      4. 原容器（若存在）先 lxc-stop，挪到 {name}.bak-{ts}（config 改名 config.orig，避免被登记成容器）
      5. 新目录就位；原 .snapshots 移入新目录；删除旧目录；原来在运行则重新启动

    task_key: 如果提供，进度会写到任务文件（_save_task）并通过 on_progress 回调
    task_mode: "create"（从备份创建新容器）或 "restore"（恢复已有容器），决定任务文件的 key
    on_progress(msg, pct): 进度回调，pct=-1 表示 indeterminate
    result: 可选 dict，写入 existed（恢复前容器是否存在）/ was_running

    Returns: (success, error_msg_or_none)
    """
    if result is None:
        result = {}
    total_size = 0
    try:
        total_size = os.path.getsize(backup_path)
    except Exception:
        pass

    started_at = _task_started_at(task_mode, task_key) if task_key else int(time.time())

    def _update(msg, pct=-1, current=0):
        if task_key:
            task = {
                "status": "running",
                "started_at": started_at,
                "msg": msg,
                "pct": pct,          # -1 = indeterminate
                "total_size": total_size,
                "current_size": current,
            }
            _save_task(task_mode, task_key, task)
        if on_progress:
            on_progress(msg, pct)

    def _fail(msg):
        logger.error("从备份恢复 %s 失败: %s", newname, msg)
        if task_key:
            _save_task(task_mode, task_key, {"status": "error", "msg": msg, "pct": 0,
                                             "started_at": started_at})
        return False, msg

    if not validate_container_name(newname):
        return _fail("容器名称格式无效")
    if not STORAGE_IS_BTRFS:
        return _fail("当前存储卷不是 btrfs，无法恢复 .zfs.xz 备份（仅 btrfs 卷支持）")

    container_dir = os.path.join(LXC_PATH, newname)
    existed = os.path.isdir(container_dir)
    result.update(existed=existed, was_running=False)
    if existed and task_mode == "create":
        return _fail(f"容器 {newname} 已存在")

    ts = time.strftime("%Y%m%d-%H%M%S")
    work_dir = os.path.join(LXC_PATH, f".restore-{newname}-{ts}")   # 以 . 开头，不会被当成容器登记
    staging = os.path.join(work_dir, ".restore_tmp")
    bak_dir = f"{container_dir}.bak-{ts}"
    swapped = installed = was_running = False

    def _on_read(done):
        pct = min(90, done * 90 // total_size)
        _update(f"正在解压恢复... {min(100, done * 100 // total_size)}%", pct, done)

    err_msg = None
    try:
        _update("正在解压恢复...", 0)
        os.makedirs(staging)
        received, readonly = _btrfs_receive_backup(backup_path, staging, total_size, _on_read)

        _update("正在生成可写根文件系统...", 92, total_size)
        new_rootfs = os.path.join(work_dir, "rootfs")
        if readonly:
            # 无任何错误时 receive 产出只读子卷：snapshot 出可写 rootfs，再删除只读子卷
            rc, _, err = btrfs_run(["subvolume", "snapshot", received, new_rootfs], timeout=900)
            if rc != 0:
                raise RuntimeError(f"创建可写 rootfs 失败: {err.strip()[:300]}")
            rc, _, err = btrfs_run(["subvolume", "delete", received], timeout=900)
            if rc != 0:
                raise RuntimeError(f"删除只读临时子卷失败: {err.strip()[:300]}")
        else:
            # 有被容忍的 trim_acl 错误时子卷本身就是可写的（ro=false），直接就位
            os.rename(received, new_rootfs)
        os.rmdir(staging)

        _update("正在配置容器...", 95, total_size)
        if existed:
            _write_restored_config(container_dir, work_dir, newname)
        else:
            with open(os.path.join(work_dir, "config"), "w") as f:
                f.write(minimal_container_config(
                    newname, os.path.join(container_dir, "rootfs"), owner_from_rootfs(new_rootfs)))

        if existed:
            was_running = _container_running(newname)
            result["was_running"] = was_running
            if was_running:
                _update("正在停止原容器...", 96, total_size)
                run_lxc("stop", ["-n", newname, "-t", "30"], timeout=60)
                if _container_running(newname):
                    raise RuntimeError("无法停止原容器")
            os.rename(container_dir, bak_dir)
            swapped = True
            if os.path.isfile(os.path.join(bak_dir, "config")):
                os.rename(os.path.join(bak_dir, "config"), os.path.join(bak_dir, "config.orig"))
        elif os.path.lexists(container_dir):
            raise RuntimeError(f"容器目录 {container_dir} 已被占用")
        os.rename(work_dir, container_dir)
        installed = True
    except subprocess.TimeoutExpired:
        err_msg = "恢复超时"
    except Exception as e:
        logger.exception("从备份恢复 %s 出错: %s", newname, e)
        err_msg = f"恢复失败: {e}"

    if err_msg:
        # 回滚：原容器原样放回，删除临时目录，原来在运行则重新启动
        if swapped and not installed:
            try:
                orig_cfg = os.path.join(bak_dir, "config.orig")
                if os.path.isfile(orig_cfg) and not os.path.exists(os.path.join(bak_dir, "config")):
                    os.rename(orig_cfg, os.path.join(bak_dir, "config"))
                if not os.path.lexists(container_dir):
                    os.rename(bak_dir, container_dir)
                else:
                    logger.error("回滚：%s 已存在，原容器保留在 %s，请手动处理", container_dir, bak_dir)
            except Exception as e:
                logger.error("回滚原容器失败（原容器在 %s）: %s", bak_dir, e)
        try:
            _delete_path_with_subvols(work_dir)
        except Exception as e:
            logger.warning("清理临时目录 %s 失败: %s", work_dir, e)
        if was_running:
            r = run_lxc("start", ["-d", "-n", newname], timeout=30)
            if r.get("code") != 0:
                logger.warning("回滚后启动原容器 %s 失败: %s", newname, r.get("stderr"))
        return _fail(err_msg)

    done_msg = "恢复完成"
    if swapped:
        _update("正在清理旧容器...", 98, total_size)
        try:
            old_snaps = os.path.join(bak_dir, SNAP_DIRNAME)
            new_snaps = os.path.join(container_dir, SNAP_DIRNAME)
            if os.path.isdir(old_snaps) and not os.path.lexists(new_snaps):
                os.rename(old_snaps, new_snaps)   # 保留原有快照
            if not _delete_path_with_subvols(bak_dir):
                logger.warning("旧容器目录未能完全删除，请手动清理: %s", bak_dir)
        except Exception as e:
            logger.warning("清理旧容器目录 %s 失败: %s", bak_dir, e)
        if was_running:
            r = run_lxc("start", ["-d", "-n", newname], timeout=30)
            if r.get("code") != 0:
                logger.warning("恢复后启动容器 %s 失败: %s", newname, r.get("stderr"))
                done_msg = "恢复完成，但启动失败，请手动启动"
            else:
                logger.info("恢复后容器 %s 已启动", newname)

    if task_key:
        task = {
            "status": "done",
            "started_at": started_at,
            "msg": done_msg,
            "pct": 100,
            "total_size": total_size,
            "current_size": total_size,
        }
        _save_task(task_mode, task_key, task)
        def _cleanup():
            time.sleep(1800)
            _delete_task(task_mode, task_key)
        threading.Thread(target=_cleanup, daemon=True).start()

    logger.info("恢复完成: %s → %s", backup_path, container_dir)
    return True, None


def run_backup_restore_task(backup_path, name, task_mode="restore", net_params=None):
    """后台线程入口（恢复已有容器 / 从备份创建新容器共用）。任何异常都写 error 任务状态，不会停在 running。

    - 恢复已有容器：沿用原 config，不改网络；是否启动由 restore_zfs_backup 按原运行状态决定
    - 新容器：生成最简 config 后走 _after_create 网络逻辑并启动
    """
    info = {}
    try:
        ok, err = restore_zfs_backup(backup_path, name, task_key=name, task_mode=task_mode, result=info)
    except Exception as e:
        logger.exception("从备份恢复 %s 异常: %s", name, e)
        ok, err = False, f"恢复失败: {e}"
    if not ok:
        _save_task(task_mode, name, {"status": "error", "msg": err or "恢复失败", "pct": 0,
                                     "started_at": _task_started_at(task_mode, name)})
        return False
    if info.get("existed"):
        return True
    try:
        _after_create(name, **(net_params or {}))
        _start_result = run_lxc("start", ["-d", "-n", name], timeout=15)
        if _start_result["code"] != 0:
            logger.warning("从备份创建后启动容器 %s 失败: %s", name, _start_result["stderr"])
        else:
            logger.info("从备份创建后容器 %s 已启动", name)
    except Exception as e:
        logger.exception("从备份创建 %s 后处理失败: %s", name, e)
    return True


def validate_container_name(name):
    """校验容器名：仅允许字母数字开头，包含字母数字.-_"""
    # fullmatch：re.match 的 $ 会放过结尾的 "\n"
    if not isinstance(name, str) or not name or len(name) > 128 or \
            not re.fullmatch(r"[a-zA-Z0-9][-a-zA-Z0-9_.]*", name):
        return False
    return True


# ── 容器配置编辑的安全校验 ──────────────────────
# 这些键改了就等于绕开容器隔离（宿主 root 执行命令、挂载任意宿主路径、关闭安全策略）；
# 值与现有配置相同则放行（编辑器会把整份配置原样提交），只有新增/修改才校验。
CONFIG_PROTECTED_KEYS = frozenset((
    "lxc.rootfs.backend", "lxc.mount.auto",
    "lxc.aa_profile", "lxc.apparmor.profile", "lxc.apparmor.allow_nesting", "lxc.apparmor.allow_incomplete",
    "lxc.seccomp.profile", "lxc.seccomp",
    "lxc.cap.drop", "lxc.cap.keep",
    "lxc.autodev", "lxc.console", "lxc.console.path", "lxc.console.logfile",
    "lxc.cgroup.devices.allow", "lxc.cgroup.devices.deny",
    "lxc.cgroup2.devices.allow", "lxc.cgroup2.devices.deny",
    "lxc.idmap", "lxc.id_map", "lxc.init.cmd", "lxc.execute.cmd", "lxc.log.file", "lxc.namespace.share.net",
))
CONFIG_KEY_RE = re.compile(r"lxc\.[A-Za-z0-9_.\-]+")
LXC_CONFIG_INCLUDE_ROOT = "/usr/share/lxc/config"


def _parse_config_values(lines):
    """{键: [值, ...]}（忽略注释与空行，键值去首尾空白）"""
    vals = {}
    for line in lines or []:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        vals.setdefault(k.strip(), []).append(v.strip())
    return vals


def _config_line_error(name, key, value, lxc_path):
    """单条（新增/修改的）配置的安全规则。合格返回 None，否则返回原因"""
    if key == "lxc.hook" or key.startswith("lxc.hook."):
        return "lxc.hook.* 会在宿主上以 root 执行任意命令，不允许通过界面设置"
    if key in ("lxc.mount.fstab", "lxc.mount"):
        return "lxc.mount.fstab 引用宿主上的 fstab 文件，其中的挂载源无法校验，请改用 lxc.mount.entry"
    if key == "lxc.mount.entry":
        fields = value.split()
        if len(fields) < 2:
            return "lxc.mount.entry 格式应为「源路径 容器内路径 类型 选项」"
        src = fields[0]
        if not src.startswith("/"):
            # proc/sysfs/tmpfs 等伪文件系统源不是宿主路径
            if re.fullmatch(r"(?:proc|sysfs|tmpfs|devpts|mqueue|cgroup2?|none)", src):
                return None
            return f"挂载源 {src} 不是绝对路径（只允许 /volN/ 下的文件夹或 proc/sysfs/tmpfs 等伪文件系统）"
        real = _resolve_host_path(src.replace("\\040", " "))
        if not is_vol_data_path(real):
            return f"挂载源 {src} 不在存储空间数据区（/vol1、/vol2 … 下的文件夹）内，不允许挂载宿主系统路径"
        return None
    if key == "lxc.rootfs.path":
        m = re.fullmatch(r"(?:(dir|btrfs):)?(/.*)", value)
        if not m:
            return "lxc.rootfs.path 只能是 dir:<容器目录>/rootfs 形式的路径"
        real = _resolve_host_path(m.group(2))
        base = _resolve_host_path(os.path.join(lxc_path or LXC_PATH, name).replace("\\", "/"))
        if not real or not base or not real.startswith(base.rstrip("/") + "/"):
            return f"lxc.rootfs.path 必须位于该容器目录 {base} 内"
        return None
    if key == "lxc.include":
        real = _resolve_host_path(value)
        if not real or not real.startswith(LXC_CONFIG_INCLUDE_ROOT + "/"):
            return f"lxc.include 只能引用 {LXC_CONFIG_INCLUDE_ROOT}/ 下的系统配置文件"
        return None
    if key in CONFIG_PROTECTED_KEYS:
        return f"{key} 是安全敏感配置，不允许通过界面修改"
    return None


def check_config_updates(name, existing_lines, updates, lxc_path=None):
    """校验 PUT /api/lxc/{name}/config 的 updates。返回 None 或错误说明（含是哪一行、为什么）。
    与现有配置相同的键值直接放行，所以应用自己写的 config（rootfs/include/apparmor 等）可以原样保存。"""
    existing = _parse_config_values(existing_lines)
    for k, v in updates.items():
        key, value = str(k).strip(), str(v).strip()
        line = f"{key} = {value}"
        if not CONFIG_KEY_RE.fullmatch(key):
            return f"配置行「{line}」无效：键名必须是 lxc.xxx 形式"
        if value in existing.get(key, []):
            continue
        err = _config_line_error(name, key, value, lxc_path)
        if err:
            return f"配置行「{line}」被拒绝：{err}"
    return None


def get_container_rootfs(name):
    """获取容器 rootfs 真实路径

    读取 lxc.rootfs.path 判断类型：
    - dir:/path / btrfs:/path / zfs:/path → 去掉前缀直接返回
    - 其他                                → 回退 LXC_PATH/{name}/rootfs
    """
    config_path = os.path.join(LXC_PATH, name, "config")
    rootfs_path = None
    try:
        with open(config_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("lxc.rootfs.path"):
                    _, val = line.split("=", 1)
                    val = val.strip()
                    for _pfx in ("dir:", "btrfs:", "zfs:"):
                        if val.startswith(_pfx):
                            rootfs_path = val[len(_pfx):].strip()
                            break
                    else:
                        rootfs_path = os.path.join(LXC_PATH, name, "rootfs")
                    break
    except Exception:
        pass
    # 最终回退
    if not rootfs_path or not os.path.isdir(rootfs_path):
        rootfs_path = os.path.join(LXC_PATH, name, "rootfs")
    return rootfs_path


def write_container_network_config(name):
    """向容器 rootfs 写入 DHCP 网络配置
    自动检测容器使用的网络管理系统：
    - netplan (Ubuntu 18.04+): 写 /etc/netplan/01-netcfg.yaml
    - ifupdown (Debian 等): 写 /etc/network/interfaces.d/eth0
    并自动尝试应用配置"""
    rootfs_path = get_container_rootfs(name)
    if not os.path.isdir(rootfs_path):
        logger.warning("容器 %s rootfs 不存在，跳过网络配置", name)
        return

    # 安全检查：确保 rootfs 路径在已知存储目录之下，防止越界写入
    real_rootfs = os.path.realpath(rootfs_path)
    safe_prefixes = [
        os.path.realpath(LXC_PATH),
        "/var/lib/lxc",
        "/usr/local",
    ]
    if not any(real_rootfs.startswith(p + "/") or real_rootfs == p for p in safe_prefixes):
        logger.warning("容器 %s rootfs 路径异常（%s），跳过网络配置以防污染宿主机", name, real_rootfs)
        return

    # 检测发行版
    os_release = ""
    os_release_path = os.path.join(rootfs_path, "etc", "os-release")
    if os.path.isfile(os_release_path):
        try:
            with open(os_release_path) as f:
                os_release = f.read()
        except Exception:
            pass

    is_ubuntu = "ubuntu" in os_release.lower()
    is_debian = "debian" in os_release.lower()

    try:
        # 1. Netplan (Ubuntu)
        if is_ubuntu:
            netplan_dir = os.path.join(rootfs_path, "etc", "netplan")
            os.makedirs(netplan_dir, exist_ok=True)
            netplan_cfg = os.path.join(netplan_dir, "01-netcfg.yaml")
            with open(netplan_cfg, "w") as f:
                f.write("""network:
  version: 2
  renderer: networkd
  ethernets:
    eth0:
      dhcp4: true
      dhcp6: true
""")
            os.chmod(netplan_cfg, 0o600)
            logger.info("已写入 %s netplan 配置", name)

        # 2. ifupdown (Debian 及后备)
        int_d_dir = os.path.join(rootfs_path, "etc", "network", "interfaces.d")
        os.makedirs(int_d_dir, exist_ok=True)
        with open(os.path.join(int_d_dir, "eth0"), "w") as f:
            f.write("auto eth0\niface eth0 inet dhcp\n")

        int_file = os.path.join(rootfs_path, "etc", "network", "interfaces")
        if os.path.isfile(int_file):
            with open(int_file) as f:
                existing = f.read()
            if "interfaces.d" not in existing:
                with open(int_file, "a") as f:
                    f.write("\nsource /etc/network/interfaces.d/*\n")
        else:
            os.makedirs(os.path.dirname(int_file), exist_ok=True)
            with open(int_file, "w") as f:
                f.write("auto lo\niface lo inet loopback\n\nsource /etc/network/interfaces.d/*\n")

        logger.info("已写入容器 %s 的 DHCP 网络配置", name)
        fix_rootfs_owners(rootfs_path, container_rootfs_owner(name), NETWORK_WRITTEN_PATHS)
        apply_written_modes(rootfs_path, NETWORK_WRITTEN_PATHS)

        # 3. 尝试应用（仅在容器运行时有效）
        pid_path = os.path.join(LXC_PATH, name, "rootfs", "..")  # just for path check
        # 通过 lxc-attach 应用网络配置，失败不阻断
        try:
            # 容器没在跑时 lxc-attach 立刻失败，不必先查状态；统一走 run_lxc（非 root 自动 sudo）
            if is_ubuntu:
                run_lxc("attach", ["-n", name, "--", "netplan", "apply"], timeout=15)
            elif is_debian:
                run_lxc("attach", ["-n", name, "--", "systemctl", "restart", "networking"], timeout=15)
            # 通用后备：直接运行 dhclient
            run_lxc("attach", ["-n", name, "--", "dhclient", "-v", "eth0"], timeout=15)
        except Exception:
            pass

    except Exception:
        logger.warning("写入容器 %s 网络配置失败（非致命）", name, exc_info=True)


# ── System info ──────────────────────────────────

def _ovs_bridges():
    """Read all OVS bridges in one query."""
    try:
        r = subprocess.run(
            ["ovs-vsctl", "--timeout=3", "list-br"],
            capture_output=True, text=True, timeout=5
        )
        return set(r.stdout.splitlines()) if r.returncode == 0 else set()
    except (OSError, subprocess.TimeoutExpired):
        return set()

def _iface_kind(name, iftype):
    """把接口归成人能看懂的几类，用于仪表盘精简展示"""
    if name.startswith("veth"):
        return "veth"
    if name == "ovs-system":
        return "ovs"
    if name == "lxcbr0":
        return "lxc-nat"
    if name == "docker0" or (name.startswith("br-") and len(name) == 15):
        return "docker"
    if name.startswith(("bond", "enp", "eno", "eth", "wlan", "wl")):
        return "physical"
    if iftype == 776:
        return "bridge"
    if iftype == 772:
        return "bond"
    return "other"


def _iface_addrs():
    """一次拿全部接口的 IPv4/IPv6（走 ip -j addr）"""
    out = {}
    try:
        r = subprocess.run(["ip", "-j", "addr", "show"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            for item in json.loads(r.stdout):
                name = item.get("ifname")
                if not name:
                    continue
                v4, v6 = [], []
                for a in item.get("addr_info", []):
                    fam = a.get("family")
                    ip = a.get("local")
                    plen = a.get("prefixlen")
                    if not ip:
                        continue
                    if fam == "inet":
                        v4.append(f"{ip}/{plen}")
                    elif fam == "inet6":
                        v6.append(f"{ip}/{plen}")
                out[name] = {"ipv4": v4, "ipv6": v6}
    except Exception:
        pass
    return out


def list_interfaces():
    """列出网络接口，含 OVS 标记、IP 与分类"""
    interfaces = []
    addrs = _iface_addrs()
    ovs = _ovs_bridges()
    sys_net = "/sys/class/net"
    if os.path.isdir(sys_net):
        for iface in sorted(os.listdir(sys_net)):
            if iface == "lo":
                continue
            try:
                with open(os.path.join(sys_net, iface, "type")) as f:
                    iftype = int(f.read().strip())
                type_map = {1: "eth", 772: "bond", 776: "bridge", 65534: "tun"}
                a = addrs.get(iface, {})
                interfaces.append({
                    "name": iface,
                    "type": type_map.get(iftype, "unknown"),
                    "kind": _iface_kind(iface, iftype),
                    "is_ovs": iface in ovs,
                    "ipv4": a.get("ipv4", []),
                    "ipv6": a.get("ipv6", []),
                })
            except: pass
    return interfaces

def get_cpu_info():
    """获取 CPU 拓扑"""
    count = 0
    cores = set()
    threads = set()
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("processor"):
                    count += 1
                elif line.startswith("core id"):
                    cores.add(line.split(":")[1].strip())
                elif line.startswith("siblings"):
                    threads.add(line.split(":")[1].strip())
    except: pass
    return {
        "count": count or 1,
        "cores": len(cores) or 1,
        "threads_per_core": max(1, count // max(1, len(cores))) if cores else 1,
    }


# ══════════════════════════════════════════════════
# 宿主 LXC 软件包：查看 / 升级（apt）
# ══════════════════════════════════════════════════
# 注意：这里更新的是宿主机上的 lxc 系统包，不是本应用自身。
LXC_UPGRADE_PACKAGES = ["lxc", "lxc-templates", "lxcfs", "liblxc-common", "liblxc1"]
# host_environment.py 安装时记录本应用新装的系统包及版本；版本变化后“卸载并清理 LXC 环境”会被拒绝
# 包归属账本：新版放在 /var/lib/lxcmanager（升级不丢），旧版在 @appconf
HOST_PACKAGE_LEDGERS = ("/var/lib/lxcmanager/host-packages.json",
                        os.path.join(os.path.dirname(SETTINGS_FILE), "host-packages.json"))
_LXC_UPGRADE_LOG_MAX = 2000          # 任务文件里最多保留的输出行数
_LXC_UPGRADE_TIMEOUT = 1800          # apt-get install 总超时（秒）
_lxc_upgrade_lock = threading.Lock()
_lxc_upgrade_running = False         # 只信内存标志：后端重启后线程已不存在，任务文件里的 running 不可信


def _sys_run(argv, timeout, use_sudo=False, env=None):
    """运行系统命令（同步，供 executor 调用）。use_sudo 且非 root 时加 sudo -n。"""
    if use_sudo and os.geteuid() != 0:
        argv = ["sudo", "-n"] + list(argv)
    run_env = dict(os.environ)
    run_env["LC_ALL"] = "C"          # 解析 apt-cache policy 输出需要英文
    if env:
        run_env.update(env)
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           env=run_env, stdin=subprocess.DEVNULL, errors="replace")
        return {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr}
    except FileNotFoundError:
        return {"code": -2, "stdout": "", "stderr": f"命令未找到: {argv[0]}"}
    except subprocess.TimeoutExpired:
        return {"code": -1, "stdout": "", "stderr": f"命令超时（{timeout}s）"}
    except Exception as e:
        return {"code": -3, "stdout": "", "stderr": str(e)}


def _deb_version_gt(a, b):
    """a > b（Debian 版本比较）；dpkg 不可用时退化为“不相等即视为更新”"""
    if not a or not b:
        return False
    r = _sys_run(["/usr/bin/dpkg", "--compare-versions", a, "gt", b], timeout=10)
    if r["code"] in (0, 1):
        return r["code"] == 0
    return a != b


def _lxc_package_versions(refresh=False):
    """读取 lxc 相关包的已装/候选版本。dpkg-query / apt-cache 只读，不需要 root。"""
    result = {
        "installed": "", "candidate": "", "upgradable": False,
        "packages": [], "running_containers": 0,
        "refreshed": False, "refresh_error": "",
        "upgrade_running": _lxc_upgrade_running,
    }
    if refresh:
        if _lxc_upgrade_running:
            result["refresh_error"] = "升级进行中，跳过 apt-get update"
        else:
            r = _sys_run(["/usr/bin/apt-get", "update", "-q"], timeout=120, use_sudo=True,
                         env={"DEBIAN_FRONTEND": "noninteractive"})
            if r["code"] == 0:
                result["refreshed"] = True
            else:
                result["refresh_error"] = (r["stderr"] or r["stdout"]).strip()[-500:] or f"apt-get update 失败 (rc={r['code']})"

    installed = {}
    r = _sys_run(["/usr/bin/dpkg-query", "-W", "-f=${Package}\t${Version}\t${db:Status-Abbrev}\n"]
                 + LXC_UPGRADE_PACKAGES, timeout=20)
    # 有包未安装时 dpkg-query 返回 1，但已安装包的行照样输出
    for line in r["stdout"].splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[2].startswith("i"):
            installed[parts[0].split(":")[0]] = parts[1].strip()

    candidate = {}
    r = _sys_run(["/usr/bin/apt-cache", "policy"] + LXC_UPGRADE_PACKAGES, timeout=30)
    cur = None
    for line in r["stdout"].splitlines():
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            cur = line.rstrip()[:-1].split(":")[0]
        elif cur and line.strip().startswith("Candidate:"):
            v = line.split(":", 1)[1].strip()
            candidate[cur] = "" if v == "(none)" else v

    any_up = False
    for p in LXC_UPGRADE_PACKAGES:
        inst = installed.get(p, "")
        cand = candidate.get(p, "")
        up = bool(inst and cand and _deb_version_gt(cand, inst))
        any_up = any_up or up
        result["packages"].append({"name": p, "installed": inst, "candidate": cand, "upgradable": up})
    result["installed"] = installed.get("lxc", "")
    result["candidate"] = candidate.get("lxc", "")
    result["upgradable"] = any_up

    rr = run_lxc("ls", ["--running", "-1"], timeout=10)
    if rr["code"] == 0:
        result["running_containers"] = len([n for n in rr["stdout"].split() if n.strip()])
    return result


def _refresh_private_mirror_template():
    """lxc-templates 升级后，按新的系统 lxc-download 重新生成私有镜像模板。

    与 cmd/upgrade_callback 一样调用 host_environment.private_mirror_template：
    只写 APP_ROOT/templates/lxc-download-mirror，**不改** /usr/share/lxc/templates 下的包文件
    （改了会被 dpkg --verify 判为本地修改，卸载时阻止清理 LXC 环境）。返回一行说明。"""
    try:
        from pathlib import Path as _Path
        _hostenv.private_mirror_template(_Path(APP_ROOT))
        target = os.path.join(APP_ROOT, "templates", "lxc-download-mirror")
        if os.path.isfile(target):
            return f"已按新版 lxc-download 重新生成私有镜像模板 {target}"
        return "系统 lxc-download 模板不存在，未生成私有镜像模板"
    except Exception as e:
        return f"重新生成私有镜像模板失败（镜像源下载可能仍用旧模板）: {e}"


def _ledger_packages_changed(before, after):
    """返回安装记录里登记过、且本次升级改变了版本的包名列表（读不到记录则返回空）"""
    owned = None
    for path in HOST_PACKAGE_LEDGERS:
        try:
            with open(path, encoding="utf-8") as f:
                owned = json.load(f).get("packages", {})
            break
        except Exception:
            continue
    if owned is None:
        return []
    changed = []
    for name in owned:
        base = name.split(":", 1)[0]
        if base in before and before.get(base) != after.get(base):
            changed.append(base)
    return changed


def _lxc_upgrade_worker():
    """后台线程：apt-get install --only-upgrade，输出逐行写任务文件"""
    task = {"status": "running", "msg": "正在升级 LXC 软件包...", "log": [],
            "started_at": int(time.time()), "finished_at": 0, "returncode": None}
    _save_task("sysupgrade", "lxc", task)

    def _log(line):
        task["log"].append(line.rstrip("\n"))
        if len(task["log"]) > _LXC_UPGRADE_LOG_MAX:
            del task["log"][:len(task["log"]) - _LXC_UPGRADE_LOG_MAX]

    try:
        before = {p["name"]: p["installed"] for p in _lxc_package_versions(refresh=False)["packages"]}
    except Exception:
        before = {}

    proc = None
    killer = None
    try:
        # --no-install-recommends：升级时不顺带装入新的推荐包（与安装阶段的最小化原则一致）
        argv = ["/usr/bin/apt-get", "install", "-y", "--only-upgrade", "--no-install-recommends",
                # 配置文件冲突时保留本地版本，否则 dpkg 会停下来问（stdin 是 /dev/null，直接失败）
                "-o", "Dpkg::Options::=--force-confdef",
                "-o", "Dpkg::Options::=--force-confold"] + LXC_UPGRADE_PACKAGES
        if os.geteuid() != 0:
            argv = ["sudo", "-n"] + argv
            # 部署分支的 /etc/sudoers.d/lxcmanager 只放行 lxc-* 命令，服务帐号身份下这里通常会被 sudo 拒绝
            _log("[提示] 后端未以 root 运行，apt-get 需经 sudo -n；若被拒绝，请以 root 运行后端或在宿主手动执行下列命令")
        env = dict(os.environ)
        env["DEBIAN_FRONTEND"] = "noninteractive"
        env["APT_LISTCHANGES_FRONTEND"] = "none"
        _log("$ " + " ".join(argv))
        _save_task("sysupgrade", "lxc", task)
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=env,
                                text=True, errors="replace", bufsize=1)
        killer = threading.Timer(_LXC_UPGRADE_TIMEOUT, lambda: proc.kill())
        killer.daemon = True
        killer.start()
        last_save = 0.0
        for line in proc.stdout:
            _log(line)
            now = time.time()
            if now - last_save >= 1.0:
                _save_task("sysupgrade", "lxc", task)
                last_save = now
        rc = proc.wait()
        task["returncode"] = rc
        _log(f"[apt-get 退出码 {rc}]")
    except Exception as e:
        rc = -1
        task["returncode"] = rc
        _log(f"[启动 apt-get 失败: {e}]")
    finally:
        if killer:
            killer.cancel()
        if proc and proc.stdout:
            try: proc.stdout.close()
            except Exception: pass

    # 无论 apt 成功与否都重新生成私有镜像模板：即便半途失败，lxc-templates 也可能已被替换
    try:
        _log("[后处理] " + _refresh_private_mirror_template())
    except Exception as e:
        _log(f"[后处理异常] {e}")

    try:
        after = _lxc_package_versions(refresh=False)
        task["versions_after"] = after.get("packages", [])
        changed = _ledger_packages_changed(before, {p["name"]: p["installed"] for p in task["versions_after"]})
        if changed:
            _log("[提示] 以下系统包由本应用安装、本次升级改变了版本：" + ", ".join(changed)
                 + "。卸载本应用时“清理本应用安装的 LXC 环境”将因版本与安装记录不符而被拒绝，"
                 + "只能选择仅卸载管理器（容器与 LXC 环境保留）。")
    except Exception:
        pass
    task["status"] = "done" if task.get("returncode") == 0 else "error"
    task["msg"] = "LXC 升级完成" if task["status"] == "done" else f"LXC 升级失败（退出码 {task.get('returncode')}），详见输出"
    task["finished_at"] = int(time.time())
    _save_task("sysupgrade", "lxc", task)
    logger.info("LXC 软件包升级结束: %s", task["msg"])


def _lxc_upgrade_runner():
    """线程入口：保证任何异常下都会清掉运行标志并落盘错误状态"""
    global _lxc_upgrade_running
    try:
        _lxc_upgrade_worker()
    except Exception as e:
        logger.exception("LXC 升级线程异常: %s", e)
        _save_task("sysupgrade", "lxc", {"status": "error", "msg": f"升级线程异常: {e}",
                                         "log": [], "finished_at": int(time.time())})
    finally:
        with _lxc_upgrade_lock:
            _lxc_upgrade_running = False


def start_lxc_upgrade():
    """启动升级线程；已有升级在跑返回 False"""
    global _lxc_upgrade_running
    with _lxc_upgrade_lock:
        if _lxc_upgrade_running:
            return False
        _lxc_upgrade_running = True
    # 先同步写一次 running，免得前端第一次轮询读到上一次的 done/error 就停了
    _save_task("sysupgrade", "lxc", {"status": "running", "msg": "正在启动升级...", "log": [],
                                     "started_at": int(time.time())})
    try:
        threading.Thread(target=_lxc_upgrade_runner, daemon=True, name="lxc-upgrade").start()
    except Exception:
        with _lxc_upgrade_lock:
            _lxc_upgrade_running = False
        raise
    return True

# ══════════════════════════════════════════════════
# 管理员校验
# ══════════════════════════════════════════════════
# fnOS 统一网关转发请求时会附带 X-Trim-Userid / X-Trim-Isadmin / X-Trim-Username 等头。
# 带 X-Trim-Isadmin 且不是管理员 → 403；不带该头的请求（root 在本机直连 socket，如 curl --unix-socket 调试）放行——
# socket 权限为 0660 root:root，能连上的只有 root 与网关。

ADMIN_ONLY_MSG = "仅管理员可使用 LXC 容器管理"
TRIM_ISADMIN_TRUE = frozenset(("1", "true", "True", "yes"))
_TRIM_HEADER_LOG_LIMIT = 3
_trim_header_log_lock = threading.Lock()
_trim_header_logged = 0


def secure_socket_permissions(path):
    """socket 固定为 0660 root:root：只有 root（含以 root 运行的统一网关）能连接这个以 root 运行的 API"""
    if _is_root():
        try:
            os.chown(path, 0, 0)
        except OSError as e:
            logger.warning("设置 socket 属主失败 %s: %s", path, e)
    os.chmod(path, 0o660)


def is_api_path(path):
    path = path or ""
    gw_api = GATEWAY_PREFIX.rstrip("/") + "/api"
    return any(path == p or path.startswith(p + "/") for p in ("/api", gw_api))


def _trim_headers(headers):
    """{小写头名: 值}，只取 X-Trim-* 头（兼容 aiohttp CIMultiDict 与普通 dict）"""
    return {str(k).lower(): str(v) for k, v in headers.items() if str(k).lower().startswith("x-trim-")}


def log_trim_headers_once(headers):
    """启动后前 3 个带 X-Trim-* 头的请求：记录收到了哪些头名与 isadmin 的值（不记录其他头的值，避免泄露 token）"""
    global _trim_header_logged
    trim = _trim_headers(headers)
    if not trim:
        return False
    with _trim_header_log_lock:
        if _trim_header_logged >= _TRIM_HEADER_LOG_LIMIT:
            return False
        _trim_header_logged += 1
        n = _trim_header_logged
    logger.info("网关请求头检查 %d/%d: X-Trim 头=%s isadmin=%r", n, _TRIM_HEADER_LOG_LIMIT,
                ",".join(sorted(trim)), trim.get("x-trim-isadmin"))
    return True


def trim_request_is_admin(headers):
    """True：放行（无 X-Trim-Isadmin 头，或其值表示管理员）；False：网关标明的非管理员"""
    trim = _trim_headers(headers)
    if "x-trim-isadmin" not in trim:
        return True
    return trim["x-trim-isadmin"].strip() in TRIM_ISADMIN_TRUE


def terminal_session_identity(headers):
    """终端 WebSocket 建连身份：返回 (允许, uid)。uid 取 X-Trim-Userid（只允许数字/字母等短标识，
    其他内容记为 "?"）；没有网关头（root 本机直连）记为 "local"。规则与 admin middleware 相同。"""
    trim = _trim_headers(headers)
    raw_uid = trim.get("x-trim-userid")
    if raw_uid is None:
        uid = "local" if "x-trim-isadmin" not in trim else "?"
    else:
        uid = raw_uid.strip() if re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", raw_uid.strip()) else "?"
    return trim_request_is_admin(headers), uid


def admin_guard_denies(path, headers):
    """/api/* 请求（含 WebSocket 终端）的管理员校验：返回 True 表示应回 403"""
    log_trim_headers_once(headers)
    return is_api_path(path) and not trim_request_is_admin(headers)


# ══════════════════════════════════════════════════
# API Handlers
# ══════════════════════════════════════════════════

if HAS_AIOHTTP:

    @web.middleware
    async def admin_guard_middleware(request, handler):
        if admin_guard_denies(request.path, request.headers):
            logger.warning("拒绝非管理员请求: %s %s", request.method, request.path)
            return web.json_response({"success": False, "error": ADMIN_ONLY_MSG}, status=403)
        return await handler(request)

    # ── Static files ──
    def _index_response():
        """index.html 必须禁用缓存：升级后浏览器若继续用旧页面，网络下拉仍是旧选项"""
        resp = web.FileResponse(os.path.join(UI_DIR, 'index.html'))
        resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        resp.headers['Pragma'] = 'no-cache'
        resp.headers['Expires'] = '0'
        return resp

    async def handle_index(request):
        return _index_response()

    async def handle_static(request):
        filename = request.match_info.get('filename', '')
        if not filename or filename.endswith('/'):
            return _index_response()
        # 防止路径穿越：normpath 后必须仍在 UI_DIR 内
        filepath = os.path.normpath(os.path.join(UI_DIR, filename))
        ui_real = os.path.realpath(UI_DIR)
        if not filepath.startswith(os.path.normpath(UI_DIR) + os.sep):
            return web.json_response({"error": "禁止访问"}, status=403)
        # realpath 再确认一次：防止 UI 目录里的符号链接指到外面
        if os.path.isfile(filepath) and _is_within(os.path.realpath(filepath), ui_real):
            return web.FileResponse(filepath)
        # Try assets/
        filepath2 = os.path.normpath(os.path.join(UI_DIR, "assets", filename))
        if not filepath2.startswith(os.path.normpath(UI_DIR) + os.sep):
            return web.json_response({"error": "禁止访问"}, status=403)
        if os.path.isfile(filepath2) and _is_within(os.path.realpath(filepath2), ui_real):
            return web.FileResponse(filepath2)
        return _index_response()

    # ── Container list ──
    async def handle_list(request):
        cons = await async_list_containers()
        return web.json_response({"success": True, "data": cons})

    async def handle_info(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        info, err = await async_get_container_info(name)
        if err:
            return web.json_response({"success": False, "error": err}, status=404)
        meta, _ = read_metadata(name)
        if meta:
            info.update(meta)
        return web.json_response({"success": True, "data": info})

    async def handle_metrics(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        sample, error = await asyncio.to_thread(collect_container_metrics, name)
        if sample is None:
            return web.json_response({"success": False, "error": error}, status=404)
        return web.json_response({"success": True, "data": sample}, headers={"Cache-Control": "no-store"})

    _metrics_all_inflight = None

    async def handle_metrics_all(request):
        """GET /api/lxc/metrics — 全部运行中/冻结容器的一次批量采样。

        多个浏览器标签页同时每秒轮询时共用同一次进行中的采集，避免线程池被重复的 lxc-info 占满。"""
        global _metrics_all_inflight
        if _metrics_all_inflight is None or _metrics_all_inflight.done():
            _metrics_all_inflight = asyncio.ensure_future(asyncio.to_thread(collect_all_container_metrics))
        try:
            data = await asyncio.shield(_metrics_all_inflight)
        except Exception as e:
            logger.warning("批量采集容器监控失败: %s", e)
            return web.json_response({"success": False, "error": f"采集失败: {e}"}, status=500)
        return web.json_response({"success": True, "data": data}, headers={"Cache-Control": "no-store"})

    async def handle_get(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        summary = await asyncio.to_thread(get_container_summary, name)
        if summary is not None:
            task = (await asyncio.to_thread(list_container_tasks)).get(name)
            if task:
                summary["task"] = task
            return web.json_response({"success": True, "data": summary})
        return web.json_response({"success": False, "error": f"容器 {name} 未找到"}, status=404)

    # ── State actions ──
    async def handle_state_action(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        action = request.match_info["action"]
        valid = {"start", "stop", "restart", "freeze", "unfreeze", "kill", "snapshot", "exec"}
        if action == "snapshot":
            # Redirect to snapshot handler
            return await handle_create_snapshot(request)
        if action == "exec":
            # POST /api/lxc/{name}/exec with JSON body: {"cmd": ["ls", "-la"]}
            # 支持 list 或 string，list 优先（安全模式，避免 shell 解析）
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"success": False, "error": "需要 JSON body"}, status=400)
            cmd_input = body.get("cmd", "")
            if isinstance(cmd_input, list):
                # 列表模式：每个元素必须是安全字符串
                cmd_list = [str(arg) for arg in cmd_input]
                for arg in cmd_list:
                    if "\x00" in arg or "\n" in arg or "\r" in arg:
                        return web.json_response({"success": False, "error": "参数包含非法字符"}, status=400)
                shell_cmd = cmd_list
            elif isinstance(cmd_input, str):
                cmd = cmd_input.strip()
                if not cmd:
                    return web.json_response({"success": False, "error": "cmd 不能为空"}, status=400)
                # 空格分割 + shlex.quote 防注入（禁止 shell 元字符展开）
                parts = cmd.split()
                if not parts:
                    return web.json_response({"success": False, "error": "cmd 格式无效"}, status=400)
                shell_cmd = ["sh", "-c", cmd]  # string 模式仍用 sh -c 但已做空白分割
            else:
                return web.json_response({"success": False, "error": "cmd 必须是字符串或数组"}, status=400)
            # 危险命令黑名单（容器内执行，限制权限命令无意义）
            # 注意：string 模式下 shell_cmd 是 ["sh","-c",cmd]，必须检查用户命令本身而不是 shell_cmd[0]
            dangerous = ("sudo", "su", "ssh", "scp", "nohup", "chmod", "chown", "passwd",
                         "wget", "curl", "nc", "netcat", "ncat", "bash -i", "python.*-i",
                         "perl.*-e", "ruby.*-e", "php.*-r", "node.*-e", "ruby -e")
            user_cmd = (cmd if isinstance(cmd_input, str) else " ".join(shell_cmd)).strip().lower()
            first = user_cmd.split()[0] if user_cmd.split() else ""
            for d in dangerous:
                pat = d.replace("*", ".*")
                if re.fullmatch(pat, first) or re.match(pat + r"(\s|$)", user_cmd):
                    return web.json_response({"success": False, "error": "禁止使用危险命令"}, status=400)
            r = await async_run_lxc("attach", ["-n", name, "--"] + shell_cmd, timeout=30)
            return web.json_response({
                "success": r["code"] == 0,
                "exit_code": r["code"],
                "stdout": r["stdout"],
                "stderr": r["stderr"],
            })
        if action not in valid:
            return web.json_response({"success": False, "error": f"无效操作: {action}"}, status=400)
        settings = load_settings()
        stop_to = parse_int(settings.get("stop_timeout", "180"), 180)
        if stop_to <= 0:
            stop_to = 180
        if action == "start":
            await async_call(apply_container_gpu_acl, name)
            r = await async_run_lxc("start", ["-d", "-n", name], timeout=30)
        elif action in ("stop", "kill"):
            ok, msg = await async_call(stop_container, name, stop_to, action == "kill")
            if not ok:
                return web.json_response({"success": False, "error": msg}, status=500)
            return web.json_response({"success": True, "message": f"容器 {name} {msg}"})
        elif action == "restart":
            ok, msg = await async_call(stop_container, name, stop_to)
            if not ok:
                return web.json_response({"success": False, "error": "重启失败：" + msg}, status=500)
            await asyncio.sleep(1)
            await async_call(apply_container_gpu_acl, name)
            r = await async_run_lxc("start", ["-d", "-n", name], timeout=30)
        elif action == "freeze":
            r = await async_run_lxc("freeze", ["-n", name], timeout=10)
        elif action == "unfreeze":
            r = await async_run_lxc("unfreeze", ["-n", name], timeout=10)
        else:
            r = await async_run_lxc("start", ["-n", name], timeout=30)
        if r["code"] != 0:
            return web.json_response({"success": False, "error": r["stderr"] or f"{action} 失败"}, status=500)
        return web.json_response({"success": True, "message": f"容器 {name} {action} 成功"})

    # ── Destroy ──
    async def handle_delete(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        orig_dir = os.path.join(LXC_PATH, name)
        # 恢复/创建任务进行中时不允许删除（恢复流程会在最后替换容器目录）
        _busy = await asyncio.to_thread(list_container_tasks)
        if _busy.get(name, {}).get("status") == "running":
            return web.json_response({"success": False, "error": "该容器正在从备份恢复/创建，请等待完成"}, status=409)

        # 托管容器：直接销毁子卷
        if container_is_zfs(name):
            dataset = zfs_container_dataset(name)
            logger.info("正在删除容器 %s，rootfs=%s", name, dataset)
            try:
                # Stop
                await async_run_lxc("stop", ["-n", name], timeout=60)
                for sig in ["TERM", "KILL"]:
                    try:
                        r = await async_run_lxc("stop", ["-n", name, "-s", sig, "-t", "3"], timeout=10)
                        if r["code"] == 0:
                            break
                    except Exception:
                        continue
                # 兜底：确认真的停了，否则删掉 rootfs 后进程会变成孤儿
                try:
                    _st = await async_run_lxc("info", ["-n", name, "-s"], timeout=10)
                    if "STOPPED" not in (_st.get("stdout") or ""):
                        await async_run_lxc("stop", ["-n", name, "-k"], timeout=20)
                except Exception:
                    pass
                # 子卷删除/rmtree 在大 rootfs 上要跑很久，放到线程里做，别卡住事件循环
                def _destroy_storage():
                    # 删除快照子卷
                    if dataset and ZFS_POOL:
                        snaps = zfs_list_snapshots(dataset, ZFS_POOL)
                        for s in snaps:
                            zfs_delete_snapshot(dataset, s["name"], ZFS_POOL)
                    # 删除 rootfs 子卷（先卸载，再销毁）
                    if dataset:
                        zfs_unmount_dataset(dataset, ZFS_POOL, force=True)
                        zfs_destroy_dataset(dataset, ZFS_POOL, recursive=True)
                    # 删除容器 config 目录
                    # 只删除本容器自己的目录；同名的 <name>.bak* 可能是用户保留的原容器数据，绝不顺带删除
                    if os.path.exists(orig_dir):
                        shutil.rmtree(orig_dir, ignore_errors=True)
                await async_call(_destroy_storage)
                # 清理 /var/lib/lxc/ 下的符号链接
                var_lxc_link = f"/var/lib/lxc/{name}"
                if os.path.islink(var_lxc_link):
                    try:
                        os.unlink(var_lxc_link)
                        logger.info("清理残留符号链接 %s", var_lxc_link)
                    except Exception as e:
                        logger.warning("清理符号链接 %s 失败: %s", var_lxc_link, e)
                await async_call(_cleanup_ovs_leftover, name)
                _forget_container_samples(name)
                logger.info("容器 %s 删除完成", name)
                return web.json_response({"success": True, "message": f"容器 {name} 已删除（子卷已销毁）"})
            except Exception as e:
                logger.exception("ZFS 容器删除失败: %s", e)
                return web.json_response({"success": False, "error": f"容器删除失败: {e}"}, status=500)

        # Dir/Overlay 容器：使用原有逻辑
        snap_list = []
        if os.path.isdir(LXC_PATH):
            prefix = f"{name}-snap-"
            for entry in sorted(os.listdir(LXC_PATH)):
                if entry.startswith(prefix) and os.path.isdir(os.path.join(LXC_PATH, entry)):
                    snap_list.append(entry)
        snap_count = len(snap_list)
        backup_count = len(list_backups(name))
        logger.info("正在删除容器 %s，发现 %d 个快照，%d 个备份文件",
                     name, snap_count, backup_count)

        await async_run_lxc("stop", ["-n", name], timeout=60)
        for sig in ['TERM', 'KILL']:
            try:
                r = await async_run_lxc("stop", ["-n", name, "-s", sig, "-t", "3"], timeout=10)
                if r["code"] == 0:
                    break
            except Exception:
                continue
        # 原来：有 lxc_snapshots 时把目录改名成 <name>.bak 再 lxc-destroy -n <name>.bak —— 该名字没在
        # /var/lib/lxc 登记，destroy 必然失败，容器就以 .bak 名字从列表消失；还会 rmtree 已有的 <name>.bak。
        # 现在直接对容器本身 destroy，带快照时用 -s 连同 LXC 快照一起删除；不对任何 .bak* 名称操作。
        destroy_args = ["-n", name, "-f"]
        if os.path.isfile(os.path.join(orig_dir, "lxc_snapshots")):
            destroy_args.append("-s")
        r = await async_run_lxc("destroy", destroy_args, timeout=300)
        if r["code"] not in (0, -1):
            logger.warning("lxc-destroy %s 返回非零: %s", name, r["stderr"])
        if r["code"] not in (0, -1) and os.path.exists(orig_dir):
            return web.json_response({"success": False, "error": r["stderr"] or f"删除 {name} 失败"}, status=500)

        destroyed_count = 0
        for snap_full in snap_list:
            logger.info("清理孤儿快照: %s", snap_full)
            sr = await async_run_lxc("stop", ["-n", snap_full], timeout=10)
            if sr["code"] not in (0, -1):
                logger.warning("孤儿快照 %s stop 异常: %s", snap_full, sr["stderr"])
            dr = await async_run_lxc("destroy", ["-n", snap_full, "-f"], timeout=300)
            if dr["code"] in (0, -1):
                destroyed_count += 1
            else:
                logger.warning("孤儿快照 %s destroy 失败: %s", snap_full, dr["stderr"])

        actual_removed = destroyed_count
        msg = f"容器 {name} 已删除"
        extra = []
        if actual_removed > 0:
            extra.append(f"连带移除 {actual_removed} 个快照")
        if backup_count > 0:
            extra.append(f"保留 {backup_count} 个备份文件（未删除）")
        if extra:
            msg += "（" + "，".join(extra) + "）"
        await async_call(_cleanup_ovs_leftover, name)
        _forget_container_samples(name)
        logger.info("删除完成: %s", msg)
        return web.json_response({"success": True, "message": msg})

    # ── Config ──
    async def handle_config_get(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        config_path = get_container_config_path(name)
        try:
            with open(config_path) as f:
                content = f.read()
            lines = [l.rstrip() for l in content.split("\n")]
            return web.json_response({"success": True, "data": lines})
        except FileNotFoundError:
            return web.json_response({"success": False, "error": f"配置文件未找到"}, status=404)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_config_update(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        updates = body.get("updates", {})
        if not isinstance(updates, dict):
            return web.json_response({"success": False, "error": "updates 必须是对象"}, status=400)
        # 键/值带换行就能在一行里塞进多条配置，绕过下面的黑名单
        for k, v in updates.items():
            if any(ch in str(k) + str(v) for ch in ("\n", "\r", "\x00")):
                return web.json_response({"success": False, "error": "配置键值不能包含换行符"}, status=400)
        config_path = get_container_config_path(name)
        try:
            with open(config_path) as f:
                lines = f.readlines()
        except FileNotFoundError:
            return web.json_response({"success": False, "error": f"配置文件未找到"}, status=404)
        new_lines = []
        updated_keys = set(updates.keys())

        # macvlan 切换时，后端自动解析正确的父接口（OVS port 或物理网卡）
        # 不依赖前端传的具体网卡名
        if "lxc.net.0.type" in updates and updates["lxc.net.0.type"] == "macvlan":
            if "lxc.net.0.link" in updates:
                resolved_link = get_primary_interface()
                requested_link = updates.get("lxc.net.0.link")
                updates = dict(updates)  # shallow copy to modify
                updates["lxc.net.0.link"] = resolved_link
                logger.info("handle_config_update: macvlan link %s → %s",
                            requested_link, resolved_link)

        # 安全校验：hook / 任意宿主挂载 / rootfs 移出容器目录 / include 非系统配置 / 安全策略键，
        # 只校验新增或修改的键值（编辑器会原样提交整份配置）
        updates = {str(k).strip(): str(v).strip() for k, v in updates.items()}
        cfg_err = check_config_updates(name, lines, updates, LXC_PATH)
        if cfg_err:
            logger.warning("拒绝容器 %s 的配置修改: %s", name, cfg_err)
            return web.json_response({"success": False, "error": cfg_err}, status=400)
        # 与现有值相同的键不改写：同一键有多行（如多条 lxc.environment / lxc.mount.entry）时，
        # 原样提交不会把所有行都改成同一个值
        existing_vals = _parse_config_values(lines)
        updates = {k: v for k, v in updates.items() if v not in existing_vals.get(k, [])}
        # removes：编辑器里被删掉的行，按「键 + 值」精确匹配删除（同一键多行时只删对应那一行）
        removes = body.get("removes", [])
        if not isinstance(removes, list):
            return web.json_response({"success": False, "error": "removes 必须是数组"}, status=400)
        remove_pairs = []
        for item in removes:
            if not isinstance(item, dict):
                return web.json_response({"success": False, "error": "removes 项格式无效"}, status=400)
            rk, rv = str(item.get("key", "")).strip(), str(item.get("value", "")).strip()
            if not rk or any(ch in rk + rv for ch in ("\n", "\r", "\x00")):
                return web.json_response({"success": False, "error": "removes 项格式无效"}, status=400)
            if rk in updates:
                continue  # 同键被修改：由 updates 改写，不再删除
            if rk in ("lxc.rootfs.path", "lxc.uts.name"):
                return web.json_response({"success": False, "error": f"不能删除 {rk}，容器依赖它启动"}, status=400)
            if rv in existing_vals.get(rk, []):
                remove_pairs.append((rk, rv))
        # adds：新增的行（同一键允许多行，如多条 lxc.mount.entry），逐条走同样的安全校验
        adds = body.get("adds", [])
        if not isinstance(adds, list):
            return web.json_response({"success": False, "error": "adds 必须是数组"}, status=400)
        add_pairs = []
        for item in adds:
            if not isinstance(item, dict):
                return web.json_response({"success": False, "error": "adds 项格式无效"}, status=400)
            ak, av = str(item.get("key", "")).strip(), str(item.get("value", "")).strip()
            if not ak or not av or any(ch in ak + av for ch in ("\n", "\r", "\x00")):
                return web.json_response({"success": False, "error": "adds 项格式无效"}, status=400)
            add_err = check_config_updates(name, lines, {ak: av}, LXC_PATH)
            if add_err:
                logger.warning("拒绝容器 %s 的配置修改: %s", name, add_err)
                return web.json_response({"success": False, "error": add_err}, status=400)
            add_pairs.append((ak, av))
        if not updates and not remove_pairs and not add_pairs:
            return web.json_response({"success": True, "message": "配置没有变化", "data": {"changed": False}})
        new_lines = []
        updated_keys = set(updates.keys())

        for line in lines:
            stripped = line.strip()
            if "=" in stripped and not stripped.startswith("#"):
                k, _, v = stripped.partition("=")
                k, v = k.strip(), v.strip()
                if k in updates:
                    new_lines.append(f"{k} = {updates[k]}\n")
                    updated_keys.discard(k)
                    continue
                if (k, v) in remove_pairs:
                    remove_pairs.remove((k, v))
                    continue
            new_lines.append(line)
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"   # 原文件末行没有换行时，避免追加的行粘到上一行
        for k in updated_keys:
            new_lines.append(f"{k} = {updates[k]}\n")
        for k, v in add_pairs:
            new_lines.append(f"{k} = {v}\n")
        try:
            with open(config_path, "w") as f:
                f.writelines(new_lines)
        except Exception as e:
            return web.json_response({"success": False, "error": f"写入配置失败: {e}"}, status=500)

        # 如果容器正在运行，自动重启生效
        try:
            r = await async_run_lxc("info", ["-n", name], timeout=10)
            running = r["code"] == 0 and "RUNNING" in r["stdout"]
            if running:
                # 先强制杀，确保完全停止
                await async_run_lxc("stop", ["-n", name, "-k", "-W", "-t", "10"], timeout=30)
                # 等待容器完全停止后再启动
                await asyncio.sleep(2)
                # 重启用 daemon 模式
                await async_run_lxc("start", ["-d", "-n", name], timeout=30)
                return web.json_response({"success": True, "message": "配置已更新，容器已自动重启生效"})
        except Exception:
            pass

        return web.json_response({"success": True, "message": "配置已更新（容器已停止，下次启动生效）"})

    # ── Metadata ──
    async def handle_set_description(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        desc = body.get("description", "")
        ok, err = write_metadata(name, "description", desc)
        if not ok: return web.json_response({"success": False, "error": err}, status=500)
        return web.json_response({"success": True, "message": "描述已更新"})

    async def handle_del_description(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        ok, err = delete_metadata(name, "description")
        if not ok: return web.json_response({"success": False, "error": err}, status=500)
        return web.json_response({"success": True, "message": "描述已删除"})

    async def handle_set_autostart(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        val = body.get("autostart", 0)
        config_path = get_container_config_path(name)
        if not os.path.isfile(config_path):
            return web.json_response({"success": False, "error": "容器配置文件不存在"}, status=404)
        if not set_lxc_autostart(name, val):
            return web.json_response({"success": False, "error": "写入 lxc.start.auto 失败"}, status=500)
        return web.json_response({"success": True, "message": f"自启动 {'开启' if val else '关闭'}"})

    async def handle_system_devices(request):
        """GET /api/system/devices — 宿主上可直通给容器的设备（TUN / FUSE / 核显渲染节点）"""
        return web.json_response({"success": True, "data": await async_call(available_devices)})

    async def handle_set_devices(request):
        """PUT /api/lxc/{name}/devices — {"gpu": "renderD128"|"", "tun": bool, "fuse": bool}"""
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        if not os.path.isfile(get_container_config_path(name)):
            return web.json_response({"success": False, "error": "容器配置文件不存在"}, status=404)
        ok, err, state = await async_call(set_container_devices, name, body)
        if not ok:
            return web.json_response({"success": False, "error": err}, status=400)
        acl_msg = await async_call(apply_container_gpu_acl, name)
        running = await async_call(_container_running, name)
        msg = "已保存" + ("，重启容器后生效" if running else "")
        if acl_msg:
            msg += f"；注意：{acl_msg}"
        return web.json_response({"success": True, "message": msg, "data": state, "restart_needed": running})

    async def handle_container_processes(request):
        """GET /api/lxc/{name}/processes — 容器 cgroup 里的进程（PID、状态、等待点），排查停不下来用"""
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        def collect():
            pids = container_cgroup_pids(name)
            return {"count": len(pids), "init_gone": container_init_gone(name), "processes": describe_pids(pids, limit=200)}
        return web.json_response({"success": True, "data": await async_call(collect)})

    async def handle_set_nesting(request):
        """PUT /api/lxc/{name}/nesting — {"nesting": bool}（仅无特权容器）"""
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get("nesting"), bool):
            return web.json_response({"success": False, "error": "nesting 必须是 true/false"}, status=400)
        if not os.path.isfile(get_container_config_path(name)):
            return web.json_response({"success": False, "error": "容器配置文件不存在"}, status=404)
        ok, err, state = await async_call(set_container_nesting, name, body["nesting"])
        if not ok:
            return web.json_response({"success": False, "error": err, "data": state}, status=400)
        running = await async_call(_container_running, name)
        msg = f"Docker 兼容已{'开启' if body['nesting'] else '关闭'}" + ("，重启容器后生效" if running else "")
        return web.json_response({"success": True, "message": msg, "data": state, "restart_needed": running})

    async def handle_set_mac(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        mac = body.get("mac", "")
        if mac and not re.match(r'^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$', mac):
            return web.json_response({"success": False, "error": "MAC 地址格式无效（需为 XX:XX:XX:XX:XX:XX 格式）"}, status=400)
        config_path = get_container_config_path(name)
        try:
            with open(config_path) as f:
                lines = f.readlines()
            new_lines = []
            found = False
            for line in lines:
                stripped = line.strip()
                if stripped.startswith("lxc.net.0.hwaddr"):
                    new_lines.append(f"lxc.net.0.hwaddr = {mac}\n")
                    found = True
                else:
                    new_lines.append(line)
            if not found:
                new_lines.append(f"lxc.net.0.hwaddr = {mac}\n")
            with open(config_path, "w") as f:
                f.writelines(new_lines)
            # OVS 直连场景：hook 从这个文件读 MAC，必须同步
            if mac:
                mac_file = os.path.join(LXC_PATH, name, ".fnlxc-ovs-mac")
                if os.path.isdir(os.path.dirname(mac_file)):
                    try:
                        with open(mac_file, "w") as f:
                            f.write(mac + "\n")
                    except Exception:
                        pass
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)
        return web.json_response({"success": True, "message": "MAC 地址已更新（重启容器后生效）"})

    async def handle_set_order(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        try:
            body = await request.json()
            order = body.get("order", 0)
        except Exception:
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        ok, err = write_metadata(name, "container_order", str(order))
        if not ok: return web.json_response({"success": False, "error": err}, status=500)
        return web.json_response({"success": True, "message": "排序已更新"})

    async def handle_set_limits(request):
        """PUT /api/lxc/{name}/limits — 设置容器 CPU/内存限制。

        body：{"cpu_limit": 核心数(0=不限), "memory_limit": 字节(0=不限)}；
        兼容旧字段 {"cpu": "2" 或 "0-3", "memory": MB}。写入 config，运行中的容器同时在线生效。"""
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"success": False, "error": "无效的请求数据"}, status=400)
        ok, err, result = await async_call(set_container_limits, name, body)
        if not ok:
            return web.json_response({"success": False, "error": err}, status=400 if result is None else 500)
        return web.json_response({"success": True, "message": result["message"], "data": result})

    # ── Snapshots ──
    async def handle_snapshots(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)

        # 托管容器：用子卷快照列表
        if container_is_zfs(name):
            dataset = zfs_container_dataset(name)
            if dataset and ZFS_POOL:
                # 每个快照一次 du -sb，放线程里
                snaps = await async_call(zfs_list_snapshots, dataset, ZFS_POOL)
                return web.json_response({"success": True, "data": [
                    {"name": s["name"], "created_at": s.get("created_ts", "0"), "used": s.get("used", "0")}
                    for s in snaps
                ]})
            return web.json_response({"success": True, "data": []})
        # 非 btrfs 托管容器：没有快照能力，返回空列表（之前这里没有 return，aiohttp 直接 500）
        return web.json_response({"success": True, "data": []})

    async def handle_create_snapshot(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)

        container_dir = os.path.join(LXC_PATH, name)
        if not os.path.isdir(container_dir):
            return web.json_response({"success": False, "error": f"容器 {name} 不存在"}, status=404)

        # 支持自定义快照名或自动生成
        try:
            body = await request.json()
            user_snap = body.get("snapshot_name", "").strip()
        except Exception:
            user_snap = ""

        snap_ts = time.strftime("%y%m%d-%H%M%S")
        snap_suffix = user_snap if user_snap and _valid_snap(user_snap) else snap_ts
        snap_full_name = f"{name}-{snap_suffix}"  # ZFS snap: dataset@snap_suffix

        # 托管容器：创建子卷快照
        if not container_is_zfs(name):
            return web.json_response({"success": False, "error": "只有 btrfs 子卷容器支持快照（当前容器为 dir 目录）"}, status=400)
        dataset = zfs_container_dataset(name)
        if not dataset:
            return web.json_response({"success": False, "error": "无法获取容器 rootfs 路径"}, status=500)
        ok, snap_full = await async_call(zfs_create_snapshot, dataset, snap_suffix, ZFS_POOL)
        if not ok:
            return web.json_response({"success": False, "error": "快照创建失败"}, status=500)
        logger.info("快照 %s 创建成功: %s", name, snap_full)
        return web.json_response({"success": True, "data": {"name": snap_suffix}})

    async def handle_delete_snapshot(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        snap = request.match_info["snap"]
        if not _valid_snap(snap):
            return web.json_response({"success": False, "error": "快照名称格式无效"}, status=400)

        # 托管容器：销毁子卷快照
        if not container_is_zfs(name):
            return web.json_response({"success": False, "error": "只有 btrfs 子卷容器支持快照（当前容器为 dir 目录）"}, status=400)
        dataset = zfs_container_dataset(name)
        if not dataset:
            return web.json_response({"success": False, "error": "无法获取容器 rootfs 路径"}, status=500)
        ok = await async_call(zfs_delete_snapshot, dataset, snap, ZFS_POOL)
        if not ok:
            return web.json_response({"success": False, "error": f"快照 {snap} 删除失败"}, status=500)
        logger.info("快照 %s@%s 删除成功", dataset, snap)
        return web.json_response({"success": True, "message": f"快照 {snap} 已删除"})

    # ── Terminal (WebSocket) ──
    async def handle_terminal(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        # 建连时再校验一次管理员（不依赖 middleware 是否挂上），并把网关 UID 绑定到本会话：
        # 身份只取自握手请求头，会话内的消息只当作终端输入/尺寸，不接受任何身份字段
        ok, term_uid = terminal_session_identity(request.headers)
        if not ok:
            logger.warning("拒绝非管理员终端连接: 容器=%s uid=%s", name, term_uid)
            return web.json_response({"success": False, "error": ADMIN_ONLY_MSG}, status=403)
        logger.info("终端会话建立: 容器=%s uid=%s", name, term_uid)
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        # 接收初始消息获取终端大小
        cols, rows = 80, 24
        try:
            msg = await ws.receive(timeout=5)
            if msg.type == web.WSMsgType.TEXT:
                try:
                    cfg = json.loads(msg.data)
                    cols = int(cfg.get("cols", 80))
                    rows = int(cfg.get("rows", 24))
                except: pass
        except:
            pass

        # 选 shell：bash 优先，Alpine 之类只有 sh/ash，写死 bash 会直接进不去
        # （在 fork 之前算好：多线程进程 fork 出的子进程里只应做 exec，避免碰到被其他线程持有的锁）
        _shell = "/bin/bash"
        try:
            _rf = get_container_rootfs(name)
            if not os.path.exists(os.path.join(_rf, "bin", "bash")):
                _shell = "/bin/sh" if os.path.exists(os.path.join(_rf, "bin", "sh")) else "/bin/ash"
        except Exception:
            _shell = "/bin/sh"

        # 创建 PTY
        pid, master_fd = pty.fork()
        if pid == 0:
            # 子进程：attach 到容器（pty.fork 已创建新 session）
            try:
                os.closerange(3, 256)
            except: pass
            # 设置终端大小
            try:
                fcntl.ioctl(0, termios.TIOCSWINSZ,
                            struct.pack("HHHH", rows, cols, 0, 0))
            except: pass

            if os.geteuid() == 0:
                os.execve("/usr/bin/lxc-attach",
                          ["lxc-attach", "-n", name, "--", _shell, "-l"],
                          os.environ)
            else:
                os.execve("/usr/bin/sudo",
                          ["sudo", "-n", "/usr/bin/lxc-attach", "-n", name, "--", _shell, "-l"],
                          os.environ)
            os._exit(1)
        else:
            # 父进程：桥接 WebSocket ↔ PTY
            # 之前用 run_in_executor(os.read) 读 PTY：浏览器关掉 ws 后 ws_to_pty 结束，但 gather 还在等
            # pty_to_ws，而它卡在 os.read 里直到 shell 退出；SIGKILL 又在 gather 之后才发——
            # 结果每关一个终端就泄漏一个 executor 线程 + 一个 lxc-attach 进程 + 一个 pty fd，
            # 线程池耗尽后所有 async_run_lxc 全部排队。改为非阻塞 fd + loop.add_reader，不占线程。
            loop = asyncio.get_event_loop()
            closed = False
            pty_queue = asyncio.Queue()

            def set_size(c, r):
                try:
                    fcntl.ioctl(master_fd, termios.TIOCSWINSZ,
                                struct.pack("HHHH", r, c, 0, 0))
                except: pass

            set_size(cols, rows)

            def _on_pty_readable():
                try:
                    data = os.read(master_fd, 4096)
                except (BlockingIOError, InterruptedError):
                    return
                except OSError:
                    data = b""   # EIO：从端已关闭（shell 退出）
                if not data:
                    # EIO/EOF 后 fd 会一直“可读”，不摘掉 reader 事件循环会空转
                    try: loop.remove_reader(master_fd)
                    except Exception: pass
                pty_queue.put_nowait(data)

            reader_added = False
            try:
                os.set_blocking(master_fd, False)
                loop.add_reader(master_fd, _on_pty_readable)
                reader_added = True
            except Exception as e:
                logger.warning("终端 add_reader 失败: %s", e)
                pty_queue.put_nowait(b"")

            async def pty_to_ws():
                nonlocal closed
                while not closed:
                    try:
                        data = await pty_queue.get()
                        if not data:
                            break
                        await ws.send_bytes(data)
                    except (ConnectionResetError, BrokenPipeError, OSError):
                        break
                    except Exception:
                        break
                if not closed:
                    closed = True
                    try: await ws.close()
                    except: pass

            async def ws_to_pty():
                nonlocal closed
                try:
                    async for msg in ws:
                        if closed: break
                        if msg.type == web.WSMsgType.TEXT:
                            d = msg.data
                            if d.startswith("{\"resize\":"):
                                try:
                                    rc = json.loads(d)
                                    set_size(int(rc["resize"][0]), int(rc["resize"][1]))
                                except: pass
                            else:
                                try:
                                    os.write(master_fd, d.encode())
                                except: pass
                        elif msg.type == web.WSMsgType.BINARY:
                            try:
                                os.write(master_fd, msg.data)
                            except: pass
                        elif msg.type == web.WSMsgType.ERROR:
                            break
                except Exception:
                    pass
                finally:
                    if not closed:
                        closed = True
                        try: await ws.close()
                        except: pass
                    # 叫醒还在等 PTY 数据的 pty_to_ws，让 gather 能结束
                    pty_queue.put_nowait(b"")

            # 并行读写
            try:
                await asyncio.gather(pty_to_ws(), ws_to_pty())
            except Exception:
                pass
            finally:
                closed = True
                if reader_added:
                    try: loop.remove_reader(master_fd)
                    except: pass
                try:
                    os.kill(pid, signal.SIGKILL)
                except: pass
                try:
                    os.waitpid(pid, 0)
                except: pass
                try:
                    os.close(master_fd)
                except: pass
                logger.info("终端会话结束: 容器=%s uid=%s", name, term_uid)

        return ws

    async def handle_restore_snapshot(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        snap = request.match_info["snap"]
        if not _valid_snap(snap):
            return web.json_response({"success": False, "error": "快照名称格式无效"}, status=400)

        # 托管容器：子卷回滚
        if container_is_zfs(name):
            dataset = zfs_container_dataset(name)
            if not dataset:
                return web.json_response({"success": False, "error": "无法获取容器 rootfs 路径"}, status=500)
            snap_full = f"{dataset}@{snap}"
            # 验证快照存在
            if not zfs_snapshot_exists(dataset, snap):
                return web.json_response({"success": False, "error": f"快照 {snap} 不存在"}, status=404)
            try:
                # Stop 容器
                await async_run_lxc("stop", ["-n", name], timeout=60)
                # 回滚（可重复恢复，原快照不丢失）；btrfs 删子卷+快照可能跑很久，放线程
                ok = await async_call(zfs_rollback, dataset, snap, ZFS_POOL)
                if not ok:
                    return web.json_response({"success": False, "error": f"快照回滚失败"}, status=500)
                # 重启容器
                await async_run_lxc("start", ["-d", "-n", name], timeout=30)
                logger.info("容器 %s 已回滚到快照 %s@%s", name, dataset, snap)
                return web.json_response({"success": True, "message": f"已从快照 {snap} 恢复到 {name}（子卷回滚）"})
            except Exception as e:
                logger.exception("快照恢复失败: %s", e)
                return web.json_response({"success": False, "error": f"ZFS 快照恢复失败: {e}"}, status=500)

        # 非托管容器不支持快照恢复
        return web.json_response({"success": False, "error": "只有 btrfs 子卷容器支持快照恢复"}, status=400)

    # ── Create/Clone variants ──
    async def handle_create(request):
        try:
            body = await request.json()
        except Exception as e:
            return web.json_response({"success": False, "error": f"无效的请求数据: {e}"}, status=400)
        name = str(body.get("name") or "")
        template = str(body.get("template") or "")
        release = str(body.get("release") or "")
        arch = str(body.get("arch") or "amd64")
        if not name:
            return web.json_response({"success": False, "error": "容器名称不能为空"}, status=400)
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$", arch) or (release and not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$", release)):
            return web.json_response({"success": False, "error": "arch/release 格式无效"}, status=400)

        # 判断是否需要走本地缓存流程
        distro_map = {
            "ubuntu": "ubuntu", "debian": "debian", "centos": "centos",
            "alpine": "alpine", "fedora": "fedora", "almalinux": "almalinux",
            "opensuse": "opensuse", "archlinux": "archlinux", "gentoo": "gentoo",
            "oracle": "oracle", "rockylinux": "rockylinux", "void": "void",
        }
        distro_key = distro_map.get(template.lower(), "")

        if not distro_key:
            return web.json_response({"success": False, "error": f"不支持的发行版模板: {template}，支持的模板: ubuntu, debian, centos, alpine, fedora, almalinux, opensuse, archlinux, gentoo, oracle, rockylinux, void"}, status=400)

        if distro_key:
            # ── 走官方 lxc-download 模板 + 清华镜像源 ──
            settings = load_settings()
            mirror = settings.get("lxc_mirror", "https://images.linuxcontainers.org")
            template_path, server = download_template(mirror)

            # btrfs backend：预建 rootfs 子卷 + 写 config（不依赖 lxc-create -B 任何后端）
            if not STORAGE_IS_BTRFS:
                return web.json_response(
                    {"success": False,
                     "error": "当前存储卷不是 btrfs，无法创建子卷容器。请把 LXC 存储目录设置到 btrfs 卷（如 /vol1/lxc）"},
                    status=500)
            dataset = f"{ZFS_BASE_DATASET}/{name}"
            ok, full_dataset = zfs_create_dataset(dataset)
            if not ok:
                logger.error("rootfs 子卷创建失败: %s", dataset)
                return web.json_response({"success": False, "error": f"rootfs 子卷创建失败: {dataset}"}, status=500)
            logger.info("rootfs 子卷 %s 创建成功", full_dataset)
            # 写 config 文件
            config_path = os.path.join(LXC_PATH, name)
            os.makedirs(config_path, exist_ok=True)
            config_file = os.path.join(config_path, "config")
            with open(config_file, "w") as f:
                f.write("lxc.include = /usr/share/lxc/config/common.conf\n")
                f.write("lxc.arch = linux64\n")
                f.write(f"lxc.rootfs.path = dir:{full_dataset}\n")
                f.write(f"lxc.uts.name = {name}\n")
                f.write("lxc.apparmor.profile = unconfined\n")
                f.write("lxc.apparmor.allow_nesting = 1\n")
            # 下载 rootfs（用 lxc-download 模板，先落到临时目录再 rsync 进子卷）
            # 先在临时目录下载，解压后 rsync 进子卷
            tmp_download = os.path.join(LXC_PATH, f".{name}.download")
            os.makedirs(tmp_download, exist_ok=True)
            tmp_rootfs = os.path.join(tmp_download, "rootfs")
            # 临时用 dir 模式下载
            dir_lxc_args = [
                "-n", f".{name}.tmp", "-t", template_path, "--",
                "--server", server, "--dist", distro_key, "--arch", arch,
            ]
            if release:
                dir_lxc_args.extend(["--release", release])
            r = await async_run_lxc("create", dir_lxc_args, timeout=600)
            if r["code"] == 0:
                def _sync_rootfs():
                    # 把 rootfs 内容搬进子卷（rsync 几 GB 要很久，放线程里跑）
                    src_rootfs = os.path.join(LXC_PATH, f".{name}.tmp", "rootfs")
                    if os.path.exists(src_rootfs):
                        # 用 rsync 把下载好的 rootfs 同步进子卷
                        if os.path.isdir(full_dataset):
                            rs = subprocess.run(
                                ["rsync", "-a", src_rootfs + "/", full_dataset + "/"],
                                capture_output=True, timeout=600
                            )
                            if rs.returncode != 0:
                                logger.warning("rsync 到子卷失败（%s），回退 copytree", rs.returncode)
                                shutil.copytree(src_rootfs, full_dataset, dirs_exist_ok=True)
                        else:
                            shutil.copytree(src_rootfs, tmp_rootfs, dirs_exist_ok=True)
                await async_call(_sync_rootfs)
                # 清理临时容器
                await async_run_lxc("destroy", ["-n", f".{name}.tmp", "-f"], timeout=30)
                shutil.rmtree(tmp_download, ignore_errors=True)
                logger.info("容器 %s 创建成功（btrfs 子卷）", name)
                network_type = body.get("network_type") or "bridge"
                await async_call(_after_create, name, **_net_params_from_body(body))
                if body.get("autostart"):
                    set_lxc_autostart(name, 1)
                    write_metadata(name, "container_order", str(body.get("container_order", 0)))
                return web.json_response({"success": True, "message": f"容器 {name} 创建成功（btrfs 子卷）", "data": {"name": name}})
            else:
                # 下载失败，销毁子卷
                await async_call(zfs_destroy_dataset, dataset, recursive=True)
                shutil.rmtree(tmp_download, ignore_errors=True)
                return web.json_response({"success": False, "error": r["stderr"] or "创建失败"}, status=500)

    async def handle_copy(request):
        """POST /api/lxc/create/copy — 子卷克隆"""
        try:
            body = await request.json()
        except Exception as e:
            return web.json_response({"success": False, "error": f"无效的数据: {e}"}, status=400)
        name = body.get("name", "")
        source = body.get("source", "")
        if not name or not source:
            return web.json_response({"success": False, "error": "name 和 source 为必填"}, status=400)
        if not validate_container_name(source):
            return web.json_response({"success": False, "error": "源容器名称格式无效"}, status=400)
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "目标容器名称格式无效"}, status=400)

        src_dataset = zfs_container_dataset(source)
        if not src_dataset:
            return web.json_response({"success": False, "error": f"源容器 {source} rootfs 路径获取失败"}, status=500)
        snap_ts = time.strftime("%y%m%d-%H%M%S")
        tmp_snap = f"_clone_src_{snap_ts}"
        try:
            # 1. 临时快照
            ok, snap_full = await async_call(zfs_create_snapshot, src_dataset, tmp_snap, ZFS_POOL)
            if not ok:
                return web.json_response({"success": False, "error": "克隆临时快照创建失败"}, status=500)
            # 2. Clone
            new_dataset = f"{ZFS_BASE_DATASET}/{name}"
            ok2, new_full = await async_call(zfs_clone, snap_full, new_dataset, ZFS_POOL)
            if not ok2:
                await async_call(zfs_delete_snapshot, src_dataset, tmp_snap, ZFS_POOL)
                return web.json_response({"success": False, "error": "克隆失败"}, status=500)
            # 3. 删除临时快照
            await async_call(zfs_delete_snapshot, src_dataset, tmp_snap, ZFS_POOL)
            # 4. 写 config
            config_path = os.path.join(LXC_PATH, name)
            os.makedirs(config_path, exist_ok=True)
            config_file = os.path.join(config_path, "config")
            with open(config_file, "w") as f:
                f.write(minimal_container_config(name, new_full, owner_from_rootfs(new_full)))
            logger.info("克隆 %s → %s (rootfs=%s)", source, name, new_full)
            network_type = body.get("network_type") or "bridge"
            await async_call(write_container_network_config, name)
            write_container_network_config_by_type(name, **_net_params_from_body(body))
            ensure_lxc_symlink(name)
            return web.json_response({"success": True, "message": f"容器 {source} 已克隆为 {name}（子卷克隆）"})
        except Exception as e:
            logger.exception("克隆失败: %s", e)
            return web.json_response({"success": False, "error": f"ZFS clone 失败: {e}"}, status=500)

    async def handle_create_from_snapshot(request):
        """POST /api/lxc/create/from-snapshot"""
        try:
            body = await request.json()
        except Exception as e:
            return web.json_response({"success": False, "error": f"无效的数据: {e}"}, status=400)
        name = body.get("name", "")
        source = body.get("source", "")
        snapshot = body.get("snapshot", "")
        if not name or not source or not snapshot:
            return web.json_response({"success": False, "error": "name/source/snapshot 为必填"}, status=400)
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        if not validate_container_name(source):
            return web.json_response({"success": False, "error": "源容器名称格式无效"}, status=400)
        if not _valid_snap(snapshot):
            return web.json_response({"success": False, "error": "快照名称格式无效"}, status=400)

        if not ZFS_POOL or not ZFS_BASE_DATASET:
            return web.json_response({"success": False, "error": "当前存储卷不是 btrfs，无法克隆"}, status=500)

        # 优先尝试从源容器获取 dataset（源容器还在的情况）
        src_dataset = None
        snap_full = None
        if container_is_zfs(source):
            src_dataset = zfs_container_dataset(source)
            if src_dataset:
                snap_full = f"{src_dataset}@{snapshot}"

        # 如果源容器已删除，通过快照名反查 dataset
        if not snap_full or not zfs_snapshot_exists(src_dataset or ZFS_BASE_DATASET, snapshot):
            found_ds, snap_full = find_snapshot_dataset(ZFS_BASE_DATASET, snapshot)
            if not found_ds:
                return web.json_response({"success": False, "error": f"快照 {snapshot} 不存在"}, status=404)
            src_dataset = found_ds

        try:
            new_dataset = f"{ZFS_BASE_DATASET}/{name}"
            ok, new_full = await async_call(zfs_clone, snap_full, new_dataset, ZFS_POOL)
            if not ok:
                return web.json_response({"success": False, "error": "克隆失败"}, status=500)
            # 写 config
            config_path = os.path.join(LXC_PATH, name)
            os.makedirs(config_path, exist_ok=True)
            config_file = os.path.join(config_path, "config")
            with open(config_file, "w") as f:
                f.write(minimal_container_config(name, new_full, owner_from_rootfs(new_full)))
            logger.info("从快照克隆 %s → %s (rootfs=%s)", snap_full, name, new_full)
            network_type = body.get("network_type") or "bridge"
            # _after_create 内含 lxc-attach（最多 3×15s），放线程里跑
            await async_call(_after_create, name, **_net_params_from_body(body))
            return web.json_response({"success": True, "message": f"已从快照 {snapshot} 创建容器 {name}（子卷克隆）"})
        except Exception as e:
            logger.exception("从快照创建容器失败: %s", e)
            return web.json_response({"success": False, "error": f"从快照创建容器失败: {e}"}, status=500)

    async def handle_create_from_backup(request):
        """POST /api/lxc/create/from-backup"""
        try:
            body = await request.json()
        except Exception as e:
            return web.json_response({"success": False, "error": f"无效的数据: {e}"}, status=400)
        name = body.get("name", "")
        backup_name = body.get("backup_name", "")
        if not name or not backup_name:
            return web.json_response({"success": False, "error": "name 和 backup_name 为必填"}, status=400)
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        if backup_migration_running():
            return web.json_response({"success": False, "error": BACKUP_MIGRATING_MSG}, status=409)
        settings = load_settings()
        parsed = parse_backup_filename(backup_name)
        if not parsed:
            return web.json_response({"success": False, "error": "备份文件名格式无效"}, status=400)
        # backup_path 使用文件名中的原始容器名定位文件（容器名已校验；再 realpath 确认在备份目录内、是普通文件）
        backup_path, st_code, err = safe_file_under(settings["backup_path"], parsed["container"], backup_name)
        ext = parsed.get("ext")  # "tar" 或 "zfs"

        if not backup_path:
            if st_code == 404:
                err = f"备份文件未找到: {os.path.join(settings['backup_path'], parsed['container'], backup_name)}"
            return web.json_response({"success": False, "error": err}, status=st_code)

        # 检查目标容器是否已存在
        target_dir = os.path.join(LXC_PATH, name)
        if os.path.isdir(target_dir):
            return web.json_response({
                "success": False, "error": f"容器 {name} 已存在，请使用恢复接口覆盖或换名"
            }, status=409)

        # 检查是否有进行中的创建任务
        # 只有 running 才算进行中；失败任务文件会残留 30 分钟，不能因此拒绝重试
        _prev = _load_task("create", name)
        if _prev and _prev.get("status") == "running":
            return web.json_response({"success": False, "error": "已有该容器的创建任务在进行中"}, status=409)

        # 根据格式路由恢复（仅支持 .zfs.xz）
        if ext != "zfs":
            return web.json_response({"success": False, "error": f"仅支持 .zfs.xz 备份格式，收到: .{ext}"}, status=400)

        # 写初始任务文件
        total_size = 0
        try:
            total_size = os.path.getsize(backup_path)
        except Exception:
            pass
        _save_task("create", name, {
            "status": "running",
            "msg": "正在准备创建容器...",
            "started_at": int(time.time()),
            "pct": -1,
            "total_size": total_size,
            "current_size": 0,
        })

        # 失败时 restore_zfs_backup 自行清理临时目录（目标目录只在最后一步才就位），这里不再 rmtree 目标目录
        threading.Thread(target=run_backup_restore_task, daemon=True,
                         args=(backup_path, name, "create", _net_params_from_body(body))).start()
        return web.json_response({
            "success": True,
            "message": f"已从备份 {backup_name} 创建容器 {name}",
            "data": {"container": name}
        }, status=202)

    async def handle_create_progress(request):
        """GET /api/lxc/create/{name}/progress — 轮询从备份创建进度"""
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        task = _load_task("create", name)
        if not task:
            return web.json_response({"success": False, "error": "没有进行中的创建任务"})
        return web.json_response({"success": True, "data": task})

    # ── Templates ──
    async def handle_templates(request):
        """GET /api/lxc/templates — 返回可用模板列表（lxc-download 发行版）"""
        # lxc-download 支持的发行版（对应官方 lxc-download 模板）
        download_distros = [
            "ubuntu", "debian", "centos", "alpine", "fedora", "almalinux",
            "opensuse", "archlinux", "gentoo", "oracle", "rockylinux", "void",
            "kali", "nixos", "openwrt", "freebsd",
        ]

        settings = load_settings()
        mirror = settings.get("lxc_mirror", "https://images.linuxcontainers.org")
        m = re.match(r"^https?://([^/]+)", mirror)
        mirror_host = m.group(1) if m else mirror

        templates = []

        # 1. lxc-download 模板（通过清华镜像源下载）
        for distro in download_distros:
            templates.append({
                "name": distro,
                "os": distro.capitalize(),
                "release": "",
                "arch": "amd64",
                "available": True,
                "cached": False,
                "local": False,
                "template_type": "download",
                "note": f"📥 通过 {mirror_host} 下载",
            })

        # 不再列出 /usr/share/lxc/templates 下的 sshd / busybox：handle_create 只支持
        # lxc-download 发行版，列出来也只会创建失败；sshd 还依赖不再安装的 lxc-templates 包。
        # 本地 rootfs 缓存走“从本地模板创建”（/api/lxc/templates/local）。

        return web.json_response({"success": True, "data": templates})
    async def handle_template_versions(request):
        """GET /api/lxc/templates/{distro}/versions — 返回某发行版所有可用版本"""
        distro = request.match_info["distro"]
        logger.info("handle_template_versions: distro=%s", distro)

        # 本地模板直接返回空版本列表
        if distro.lower() in ("sshd", "busybox"):
            return web.json_response({"success": True, "data": [{"distro": distro, "release": "", "arch": "amd64", "variant": "default", "build_date": "", "cached": True}]})

        try:
            settings = load_settings()
            mirror = settings.get("lxc_mirror", "https://images.linuxcontainers.org")
            cache_base = settings.get("cache_dir", TEMPLATE_CACHE_DIR)
            template_path, mirror_host = download_template(mirror)
            logger.info("mirror_host=%s", mirror_host)

            # Run lxc-download --list to get all versions
            r = await async_run_lxc(template_path, ["--list", "--server", mirror_host], timeout=60)
            logger.info("lxc-download rc=%d stderr=%s", r["code"], r["stderr"][:200])
            # lxc-download --list returns RC=1 even on success (has valid stdout)
            # Treat as success if stdout has the expected header line
            if not r["stdout"] or "DIST" not in r["stdout"]:
                logger.error("lxc-download --list failed: %s", r["stderr"])
                return web.json_response({"success": False, "error": f"获取版本列表失败: {r['stderr']}"}, status=500)

            versions = []
            for line in r["stdout"].split("\n"):
                line = line.strip()
                if not line or line.startswith("---") or line.startswith("DIST"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 4 and parts[0].lower() == distro.lower():
                    release = parts[1]
                    arch = parts[2]
                    # Filter: only amd64 for now
                    if arch != "amd64":
                        continue
                    variant = parts[3] if len(parts) > 3 else "default"
                    build_date = parts[4] if len(parts) > 4 else ""
                    # Check if cached
                    cached = os.path.isfile(
                        f"{cache_base}/{distro}/{release}/{arch}/{variant}/rootfs.tar.xz"
                    )
                    versions.append({
                        "distro": distro,
                        "release": release,
                        "arch": arch,
                        "variant": variant,
                        "build_date": build_date,
                        "cached": cached,
                    })

            # Sort: newest first
            versions.sort(key=lambda x: x["build_date"], reverse=True)
            return web.json_response({"success": True, "data": versions})
        except Exception as e:
            logger.exception("handle_template_versions error: %s", e)
            return web.json_response({"success": False, "error": f"获取版本列表失败: {e}"}, status=500)

    # ── Proxmox 模板源 ──
    async def handle_proxmox_templates(request):
        """GET /api/templates/proxmox — 从 Proxmox 清华源获取模板列表"""
        loop = asyncio.get_event_loop()
        settings = load_settings()
        cache_dir = settings.get("cache_dir", TEMPLATE_CACHE_DIR)

        def _fetch_list(cache_dir):
            import urllib.request
            try:
                # 抓取目录页，解析 .aplinfo 链接
                html = urllib.request.urlopen(PROXMOX_MIRROR, timeout=15).read().decode()
                results = []
                for line in html.split("\n"):
                    m = re.search(r'href="([^"]+\.aplinfo)"', line)
                    if not m:
                        continue
                    name = m.group(1)
                    # 下载 .aplinfo 获取元数据
                    try:
                        info_url = PROXMOX_MIRROR + name
                        info_text = urllib.request.urlopen(info_url, timeout=10).read().decode()
                        meta = {}
                        for iline in info_text.split("\n"):
                            if ":" in iline:
                                k, v = iline.split(":", 1)
                                meta[k.strip().lower()] = v.strip()
                        # 从 Location 字段获取真实文件名（.tar.xz 或 .tar.zst）
                        location = meta.get("location", name.replace(".aplinfo", ".tar.xz"))
                        if location.startswith("system/"):
                            location = location[7:]  # PROXMOX_MIRROR 已含 system/
                        tar_name = location
                        results.append({
                            "name": name,
                            "package": meta.get("package", name),
                            "os": meta.get("os", ""),
                            "version": meta.get("version", ""),
                            "arch": meta.get("architecture", "amd64"),
                            "description": meta.get("description", ""),
                            "size": "",
                            "tar_file": tar_name,
                            "tar_url": PROXMOX_MIRROR + tar_name,
                            "md5": meta.get("md5sum", ""),
                            "sha512": meta.get("sha512sum", ""),
                            "cached": os.path.isfile(os.path.join(cache_dir, tar_name)),
                        })
                    except:
                        # .aplinfo 获取失败，从文件名推断基本信息
                        parts = name.replace(".aplinfo", "").split("-")
                        os_name = parts[0] if parts else ""
                        # 尝试 .tar.zst（新格式），回退 .tar.xz
                        tar_name = name.replace(".aplinfo", ".tar.zst")
                        try:
                            # HEAD 探测并及时关闭；原来 GET 整个 tar 包且不 close，泄漏连接
                            _hreq = urllib.request.Request(PROXMOX_MIRROR + tar_name, method="HEAD")
                            with urllib.request.urlopen(_hreq, timeout=5) as req:
                                if req.getcode() != 200:
                                    raise Exception()
                        except:
                            tar_name = name.replace(".aplinfo", ".tar.xz")
                        results.append({
                            "name": name, "package": name.replace(".aplinfo", ""),
                            "os": os_name, "version": "", "arch": "amd64",
                            "description": "", "size": "",
                            "tar_file": tar_name,
                            "tar_url": PROXMOX_MIRROR + tar_name,
                            "md5": "", "sha512": "", "cached": False,
                        })
                return results
            except Exception as e:
                logger.error("获取 Proxmox 模板列表失败: %s", e)
                return None

        data = await loop.run_in_executor(None, lambda: _fetch_list(cache_dir))
        if data is None:
            return web.json_response({"success": False, "error": "获取模板列表失败"}, status=500)
        return web.json_response({"success": True, "data": data})

    async def handle_proxmox_download(request):
        """POST /api/templates/proxmox/download — 下载 Proxmox 模板到缓存"""
        try:
            body = await request.json()
        except:
            return web.json_response({"success": False, "error": "无效请求"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"success": False, "error": "无效请求"}, status=400)
        tar_file = body.get("file", "")
        # 下载地址只由镜像源 + 校验过的文件名拼出；客户端传来的 url 只用于核对，不直接使用（防 SSRF）
        tar_url, url_err = proxmox_template_url(tar_file, body.get("url"))
        if url_err:
            return web.json_response({"success": False, "error": url_err}, status=400)

        loop = asyncio.get_event_loop()

        def _download():
            import urllib.request, hashlib
            settings = load_settings()
            cache_dir = settings.get("cache_dir", TEMPLATE_CACHE_DIR)
            # 只有默认 <lxc_path>/template 自动创建；自定义模板路径必须已存在且可写
            if is_default_cache_dir(cache_dir, settings.get("lxc_path")):
                os.makedirs(cache_dir, exist_ok=True)
            else:
                err = check_existing_cache_dir(cache_dir)
                if err:
                    return {"ok": False, "msg": err}
            dest, _st, err = safe_file_under(cache_dir, tar_file, must_exist=False, pattern=TEMPLATE_FILENAME_RE)
            if not dest:
                return {"ok": False, "msg": err}
            if os.path.isfile(dest):
                return {"ok": True, "msg": "已存在", "path": dest}
            logger.info("下载模板: %s", tar_url)
            tmp = dest + ".download"
            try:
                # 临时文件若是残留的符号链接，先删掉（unlink 不跟随链接），再 O_EXCL|O_NOFOLLOW 新建
                if os.path.islink(tmp):
                    os.unlink(tmp)
                elif os.path.isfile(tmp):
                    os.unlink(tmp)
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW | getattr(os, "O_BINARY", 0), 0o644)
                # urlretrieve 没有超时参数：镜像源半路卡住时这个 executor 线程会永久挂起。
                # timeout 作用于每次 socket 读写（不是总时长），大文件也不受影响。
                with os.fdopen(fd, "wb") as out, urllib.request.urlopen(tar_url, timeout=60) as resp:
                    shutil.copyfileobj(resp, out, 1024 * 1024)
                os.rename(tmp, dest)
                size = os.path.getsize(dest)
                return {"ok": True, "msg": "下载成功", "path": dest, "size": size}
            except Exception as e:
                logger.error("下载失败: %s", e)
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
                return {"ok": False, "msg": str(e)}

        result = await loop.run_in_executor(None, _download)
        if result.get("ok"):
            return web.json_response({"success": True, "data": result})
        return web.json_response({"success": False, "error": result.get("msg", "下载失败")}, status=500)

    async def handle_cached_templates(request):
        """GET /api/templates/cached — 列出本地已缓存的模板文件"""
        settings = load_settings()
        cache_dir = settings.get("cache_dir", TEMPLATE_CACHE_DIR)
        loop = asyncio.get_event_loop()

        def _list():
            if not os.path.isdir(cache_dir):
                return []
            items = []
            for f in os.listdir(cache_dir):
                if TEMPLATE_FILENAME_RE.fullmatch(f) and ".." not in f:
                    fpath = os.path.join(cache_dir, f)
                    # lstat：只列普通文件，符号链接不列（创建时也会拒绝）
                    if os.path.isfile(fpath) and not os.path.islink(fpath):
                        # 从文件名推导基本信息
                        base = f.replace(".tar.xz", "").replace(".tar.gz", "").replace(".tar.zst", "")
                        parts = base.split("-")
                        os_name = parts[0] if parts else ""
                        items.append({
                            "file": f,
                            "path": fpath,
                            "size": os.path.getsize(fpath),
                            "os": os_name,
                            "arch": "amd64",
                        })
            return items

        data = await loop.run_in_executor(None, _list)
        return web.json_response({"success": True, "data": data})

    async def handle_create_from_proxmox(request):
        """POST /api/lxc/create/from-proxmox — 从缓存的 Proxmox 模板创建容器"""
        try:
            body = await request.json()
        except:
            return web.json_response({"success": False, "error": "无效请求"}, status=400)

        name = body.get("name", "").strip()
        template_file = body.get("template_file", "").strip()
        autostart = body.get("autostart", False)

        if not name or not template_file:
            return web.json_response({"success": False, "error": "缺少容器名称或模板文件"}, status=400)
        if not validate_container_name(name) or not re.fullmatch(r"[a-zA-Z0-9][-a-zA-Z0-9_]*", name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        settings = load_settings()
        cache_dir = settings.get("cache_dir", TEMPLATE_CACHE_DIR)
        lxc_path_val = settings.get("lxc_path", LXC_PATH)
        # 路径遍历防护：严格文件名正则 + realpath 仍在模板目录内 + 必须是普通文件（拒绝符号链接）
        template_path, st_code, err = safe_file_under(cache_dir, template_file, pattern=TEMPLATE_FILENAME_RE)
        if not template_path:
            if st_code == 404:
                err = f"模板文件不存在: {os.path.join(cache_dir, template_file)}"
            return web.json_response({"success": False, "error": err}, status=st_code)

        loop = asyncio.get_event_loop()

        def _create():
            """从 Proxmox 模板创建容器（btrfs 子卷 + dir 后端）"""
            import shutil, subprocess, random, tarfile

            if not STORAGE_IS_BTRFS:
                return {"ok": False, "msg": "当前存储卷不是 btrfs，无法创建子卷容器（请把 LXC 目录设到 btrfs 卷）"}

            if not os.path.isfile(template_path):
                return {"ok": False, "msg": f"模板文件不存在: {template_path}"}

            container_dir = os.path.join(lxc_path_val, name)
            if os.path.exists(container_dir):
                return {"ok": False, "msg": f"容器 {name} 已存在"}

            # 1. 创建 rootfs 子卷
            dataset = f"{ZFS_BASE_DATASET}/{name}"
            ok_ds, full_dataset = zfs_create_dataset(dataset)
            if not ok_ds:
                return {"ok": False, "msg": f"rootfs 子卷创建失败: {full_dataset}"}

            # 2. 子卷路径本身就是 rootfs（dir 后端直接写入）
            zfs_mount = full_dataset
            if not os.path.isdir(zfs_mount):
                zfs_destroy_dataset(dataset, recursive=True)
                return {"ok": False, "msg": f"rootfs 子卷不可用: {zfs_mount}"}

            try:
                _unpriv = bool(body.get("unprivileged"))
                owner = unprivileged_owner() if _unpriv else RootfsOwner()
                # 3. 解压模板到 rootfs 子卷
                if _unpriv:
                    # 无特权容器：在用户命名空间里解压，属主直接落在映射段内
                    _ok_x, _err_x = extract_template_unprivileged(template_path, zfs_mount, owner)
                    if not _ok_x:
                        zfs_destroy_dataset(dataset, recursive=True)
                        return {"ok": False, "msg": _err_x}
                elif template_path.endswith('.tar.zst'):
                    result = subprocess.run(
                        ["tar", "--zstd", "-xf", template_path, "-C", zfs_mount],
                        capture_output=True, text=True, timeout=120
                    )
                    if result.returncode != 0:
                        zfs_destroy_dataset(dataset, recursive=True)
                        return {"ok": False, "msg": f"解压失败: {result.stderr}"}
                else:
                    with tarfile.open(template_path, "r:*") as tar:
                        tar.extractall(path=zfs_mount)

                # 3b. trimacl 卷上 tar 写出的权限位不可靠（0600 会变 0755），按模板逐个改回
                _ok_m, _n_m = restore_template_modes(template_path, zfs_mount)
                logger.info("容器 %s 恢复模板权限: ok=%s 修改 %s 项", name, _ok_m, _n_m)

                # 4. 写入 LXC config（dir 后端指向子卷）
                # 网络部分统一交给 write_container_network_config_by_type 处理，
                # 避免这里再拼一份 macvlan/veth 逻辑（早期两处不一致导致桥接不通）。
                net_type_setting = body.get("network_type") or "bridge"
                hostname_val = (body.get("hostname") or "").strip() or name

                # 环境变量（每行一个 KEY=VALUE，对应 lxc.environment）
                _env_lines = ""
                for _line in (body.get("environment") or "").splitlines():
                    _line = _line.strip()
                    if _line and "=" in _line:
                        _env_lines += f"lxc.environment = {_line}\n"

                res_lines = ""
                def _posint(key):
                    v = body.get(key)
                    try:
                        v = int(v)
                    except (TypeError, ValueError):
                        return None
                    return v if v > 0 else None

                _mem = _posint("memory")
                if _mem:
                    res_lines += f"lxc.cgroup2.memory.max = {_mem}M\n"
                _swap = body.get("swap")
                if _swap not in (None, ""):
                    try:
                        _swap_i = int(_swap)
                        res_lines += f"lxc.cgroup2.memory.swap.max = {_swap_i}M\n"
                    except (TypeError, ValueError):
                        pass
                _cores = _posint("cores")
                if _cores:
                    res_lines += f"lxc.cgroup2.cpuset.cpus = 0-{_cores - 1}\n"
                _cpulim = _posint("cpu_limit")
                if _cpulim:
                    _quota = max(1000, int(_cpulim * 1000))
                    res_lines += f"lxc.cgroup2.cpu.max = {_quota} 100000\n"

                os.makedirs(container_dir, exist_ok=True)
                config = (
                    "# FnLxc - 从 Proxmox 模板创建 (btrfs 子卷)\n"
                    f"lxc.rootfs.path = dir:{full_dataset}\n"
                    f"lxc.uts.name = {hostname_val}\n"
                    "lxc.include = /usr/share/lxc/config/common.conf\n"
                    "lxc.arch = linux64\n"
                    f"lxc.start.auto = {'1' if autostart else '0'}\n"
                    "lxc.start.delay = 2\n"
                    "lxc.tty.max = 1\n"
                    + (
                        unprivileged_config_lines(owner, nesting=body.get("nesting", True) is not False)
                        if _unpriv else
                        # 特权容器：容器内 root = 宿主 root
                        "lxc.apparmor.profile = unconfined\n"
                        "lxc.apparmor.allow_nesting = 1\n"
                        "lxc.mount.auto = proc:mixed sys:mixed cgroup:mixed\n"
                        "lxc.cgroup.devices.allow = a\n"
                    )
                    + "lxc.environment = PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
                    f"{_env_lines}"
                    f"{res_lines}"
                )
                with open(os.path.join(container_dir, "config"), "w") as f:
                    f.write(config)

                # 4b. 网络配置（bridge → OVS/普通桥 veth；nat → lxcbr0 veth）
                _np = _net_params_from_body(body)
                _vlan = body.get("vlan")
                _mtu = body.get("mtu")
                try:
                    _vlan = int(_vlan) if _vlan not in (None, "") else None
                except (TypeError, ValueError):
                    _vlan = None
                try:
                    _mtu = int(_mtu) if _mtu not in (None, "") else None
                except (TypeError, ValueError):
                    _mtu = None
                write_container_network_config_by_type(
                    name, net_type_setting,
                    ipv4=_np.get("ipv4"), gateway=_np.get("gateway"),
                    ipv6=_np.get("ipv6"), ipv6_gw=_np.get("ipv6_gw"),
                    mac=(body.get("mac") or "").strip() or None,
                    vlan=_vlan, mtu=_mtu)

                # 4c. DNS：写容器内 resolv.conf（模板自带的会被覆盖，留空则不动）
                _dns = (body.get("dns_servers") or "").strip()
                _dns_domain = (body.get("dns_domain") or "").strip()
                if _dns or _dns_domain:
                    try:
                        _srv = [x.strip() for x in _dns.replace(";", ",").split(",") if x.strip()]
                        _rc = os.path.join(zfs_mount, "etc", "resolv.conf")
                        os.makedirs(os.path.dirname(_rc), exist_ok=True)
                        # 模板里常是指向 systemd-resolved 的符号链接；以宿主 root 身份
                        # 顺着链接写可能写到 rootfs 之外，先换成普通文件
                        if os.path.islink(_rc):
                            os.unlink(_rc)
                        with open(_rc, "w") as fh:
                            if _dns_domain:
                                fh.write(f"search {_dns_domain}\n")
                            for _s in _srv:
                                fh.write(f"nameserver {_s}\n")
                    except Exception as _e:
                        logger.warning("写入容器 DNS 失败: %s", _e)

                # 4d. 静态地址落盘到容器内 ifupdown 配置
                # lxc.net.0.ipv4.address 只在启动瞬间生效，模板自带的 DHCP 客户端
                # （Alpine 的 interfaces.d/eth0、Debian 的 interfaces）会把它冲掉，
                # 所以这里把静态配置写进容器内，保证重启后仍是固定地址。
                _v4_static = (body.get("ipv4_address") or "").strip()
                if _v4_static:
                    try:
                        _addr, _, _plen = _v4_static.partition("/")
                        _plen = int(_plen) if _plen else 24
                        _mask = str(__import__("ipaddress").IPv4Network(f"0.0.0.0/{_plen}").netmask)
                        _gw = (body.get("ipv4_gateway") or "").strip()
                        _blk = f"auto eth0\niface eth0 inet static\n    address {_addr}\n    netmask {_mask}\n"
                        if _gw:
                            _blk += f"    gateway {_gw}\n"
                        _d = os.path.join(zfs_mount, "etc", "network", "interfaces.d")
                        if os.path.isdir(_d):
                            with open(os.path.join(_d, "eth0"), "w") as fh:
                                fh.write(_blk)
                        else:
                            _if = os.path.join(zfs_mount, "etc", "network", "interfaces")
                            if os.path.isdir(os.path.dirname(_if)):
                                _old = ""
                                if os.path.isfile(_if):
                                    _old = open(_if).read()
                                _old = "\n".join(
                                    l for l in _old.splitlines()
                                    if not l.strip().startswith(("auto eth0", "iface eth0", "    address", "    netmask", "    gateway"))
                                )
                                with open(_if, "w") as fh:
                                    fh.write(_old.rstrip() + "\n\n" + _blk)
                    except Exception as _e:
                        logger.warning("写入容器静态网络配置失败: %s", _e)

                # 4e. Root 密码 / SSH 公钥（标准 CT 模板需要能登录进去）
                _pwd = (body.get("root_password") or "").strip()
                _key = (body.get("ssh_public_key") or "").strip()
                if _pwd:
                    _ok, _msg = set_root_password(zfs_mount, _pwd)
                    if _ok:
                        logger.info("已设置容器 %s 的 root 密码", name)
                    else:
                        logger.warning("设置容器 %s 的 root 密码失败: %s", name, _msg)
                if _key:
                    _ok, _msg = set_ssh_authorized_keys(zfs_mount, _key)
                    if _ok:
                        logger.info("已写入容器 %s 的 SSH 公钥", name)
                    else:
                        logger.warning("写入容器 %s 的 SSH 公钥失败: %s", name, _msg)
                if _pwd or _key:
                    enable_root_ssh(zfs_mount)
                # 每个容器一套自己的 SSH 主机密钥（模板自带的那套是共用的，权限也可能不对）
                regenerate_ssh_host_keys(zfs_mount, owner)

                # 5. 设置容器内 hostname
                try:
                    hostname_path = os.path.join(zfs_mount, "etc", "hostname")
                    with open(hostname_path, "w") as fh:
                        fh.write(hostname_val + "\n")
                except:
                    pass
                try:
                    hosts_path = os.path.join(zfs_mount, "etc", "hosts")
                    if os.path.isfile(hosts_path):
                        with open(hosts_path, "a") as fh:
                            fh.write(f"127.0.1.1    {name}\n")
                except:
                    pass

                # 6. symlink（网络配置已在 4b/4d 完成，这里不要再跑 DHCP 落盘，
                #    否则会把静态地址覆盖回 dhcp）
                if not (body.get("ipv4_address") or "").strip():
                    write_container_network_config(name)
                ensure_lxc_symlink(name)

                # 6b. 无特权容器：上面以宿主 root 身份新建的文件在容器里属于 nobody，
                #     sshd 会因此拒绝 authorized_keys，容器内 root 也改不了这些文件
                fix_rootfs_owners(zfs_mount, owner, CREATE_WRITTEN_PATHS)
                apply_written_modes(zfs_mount, CREATE_WRITTEN_PATHS)

                # 6c. 设备直通（核显 / TUN / FUSE），启动前写好并授权
                _devs = body.get("devices")
                if isinstance(_devs, dict) and any(_devs.get(k) for k in ("gpu", "tun", "fuse")):
                    _ok_d, _err_d, _ = set_container_devices(name, _devs)
                    if not _ok_d:
                        logger.warning("容器 %s 设备直通未生效: %s", name, _err_d)
                    else:
                        apply_container_gpu_acl(name)

                # 7. 启动容器
                lxc_start = run_lxc("start", ["-d", "-n", name], timeout=30)
                if lxc_start["code"] != 0:
                    logger.warning("容器 %s 启动失败: %s", name, lxc_start["stderr"])
                else:
                    logger.info("容器 %s 已自动启动", name)

                logger.info("容器 %s 已从模板 %s 创建成功 (btrfs)", name, template_file)
                return {"ok": True, "msg": f"容器 {name} 创建成功（btrfs 子卷）", "container_dir": container_dir}
            except Exception as e:
                logger.exception("创建容器失败: %s", e)
                zfs_destroy_dataset(dataset, recursive=True)
                if os.path.exists(container_dir):
                    shutil.rmtree(container_dir, ignore_errors=True)
                return {"ok": False, "msg": str(e)}

        result = await asyncio.wait_for(
            loop.run_in_executor(None, _create), timeout=600)
        if result.get("ok"):
            # 同步写 metadata（container_order 用于 UI 排序）
            if autostart:
                write_metadata(name, "container_order", str(body.get("container_order", 0)))
            return web.json_response({"success": True, "data": result})
        return web.json_response({"success": False, "error": result.get("msg", "创建失败")}, status=500)


    # ── Backups ──
    async def handle_list_backups(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        return web.json_response({"success": True, "data": list_backups(name)})

    async def handle_create_backup(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)

        if backup_migration_running():
            return web.json_response({"success": False, "error": BACKUP_MIGRATING_MSG}, status=409)
        # 检查是否已有备份任务在运行（且进程存活）
        with backup_tasks_lock:
            existing = backup_tasks.get(name)
            if existing and existing["status"] == "running":
                # proc 字段记录了 xz/tar 子进程，检查是否还活着
                proc = existing.get("proc")
                if proc and proc.poll() is not None:
                    # 进程已退出但状态未更新，清理 zombie task
                    del backup_tasks[name]
                    existing = None
                elif existing:
                    return web.json_response({"success": False, "error": f"容器 {name} 已有备份任务在进行中"}, status=409)

        # 在后台线程执行备份
        start_backup_task(name)
        return web.json_response({
            "success": True,
            "message": f"容器 {name} 备份已开始",
            "data": {"task_id": name}
        })

    async def handle_backup_progress(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        # 优先从文件读（文件方案），fallback 到内存 dict（兼容）
        task = _load_task("backup", name)
        if task is None:
            with backup_tasks_lock:
                task = backup_tasks.get(name)
        if not task:
            return web.json_response({"success": False, "error": "没有进行中的备份任务"}, status=404)
        resp = {
            "status": task.get("status", "unknown"),
            "current_size": task.get("current_size", 0),
            "total_size": task.get("total_size", 0),
            "rootfs_size": task.get("rootfs_size", 0),
            "elapsed": task.get("elapsed", 0),
        }
        if task["status"] == "done":
            resp["output_file"] = task.get("output_file", "")
            resp["size"] = task.get("current_size", 0)
        elif task["status"] == "error":
            resp["error"] = task.get("error", "未知错误")
        return web.json_response({"success": True, "data": resp})

    async def handle_delete_backup(request):
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        if backup_migration_running():
            return web.json_response({"success": False, "error": BACKUP_MIGRATING_MSG}, status=409)
        backup_file = request.match_info["file"]
        # 校验备份文件名格式，防止路径遍历
        parsed = parse_backup_filename(backup_file)
        if not parsed:
            return web.json_response({"success": False, "error": "备份文件名格式无效"}, status=400)
        # 备份文件名中的容器名必须与 URL 中的 name 一致，防止删除其他容器的备份
        if parsed.get("container") and parsed["container"] != name:
            return web.json_response({"success": False, "error": "备份文件与容器不匹配"}, status=403)
        settings = load_settings()
        filepath, st_code, err = safe_file_under(settings["backup_path"], name, backup_file)
        if not filepath:
            return web.json_response({"success": False, "error": "备份文件未找到" if st_code == 404 else err},
                                     status=st_code)
        try:
            os.unlink(filepath)
        except Exception as e:
            return web.json_response({"success": False, "error": f"删除备份失败: {e}"}, status=500)
        return web.json_response({"success": True, "message": f"备份 {backup_file} 已删除"})

    async def handle_restore_backup(request):
        """POST /api/lxc/{name}/backup/{file}/restore — 从备份恢复（后台异步，返回 202 后开始轮询）"""
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        backup_file = request.match_info["file"]
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        newname = str(body.get("newname") or name)
        if not validate_container_name(newname):
            return web.json_response({"success": False, "error": "新容器名称格式无效"}, status=400)
        if backup_migration_running():
            return web.json_response({"success": False, "error": BACKUP_MIGRATING_MSG}, status=409)
        settings = load_settings()
        parsed = parse_backup_filename(backup_file)
        if not parsed:
            return web.json_response({"success": False, "error": "备份文件名格式无效"}, status=400)
        # 备份文件名中的容器名必须与 URL 中的 name 一致，防止跨容器恢复
        if parsed.get("container") and parsed["container"] != name:
            return web.json_response({"success": False, "error": "备份文件与容器不匹配"}, status=403)
        ext = parsed.get("ext")  # "tar" 或 "zfs"
        if ext != "zfs":
            return web.json_response({"success": False, "error": f"仅支持 .zfs.xz 备份格式，收到: .{ext}"}, status=400)

        backup_path, st_code, err = safe_file_under(settings["backup_path"], name, backup_file)
        if not backup_path:
            if st_code == 404:
                err = f"备份文件未找到: {os.path.join(settings['backup_path'], name, backup_file)}"
            return web.json_response({"success": False, "error": err}, status=st_code)

        # 检查是否有进行中的恢复任务 —— 必须在销毁原容器之前判断（原来放在后面：先把原容器删了才报 409）；
        # 已结束（done/error）的任务文件会保留 30 分钟，不应阻止再次恢复
        _prev = _load_task("restore", newname)
        if _prev and _prev.get("status") == "running":
            return web.json_response({"success": False, "error": "已有该容器的恢复任务在进行中"}, status=409)

        # 不在这里停止/挪走原容器：restore_zfs_backup 先恢复到临时目录并校验成功，
        # 才停止原容器并替换；任一步失败都把原容器原样放回

        # 写初始任务文件
        total_size = 0
        try:
            total_size = os.path.getsize(backup_path)
        except Exception:
            pass
        _save_task("restore", newname, {
            "status": "running",
            "msg": "正在准备恢复...",
            "started_at": int(time.time()),
            "pct": -1,
            "total_size": total_size,
            "current_size": 0,
        })

        # 恢复已有容器沿用原 config、按原运行状态决定是否启动；恢复成新名字时才走 _after_create 网络逻辑
        threading.Thread(target=run_backup_restore_task, daemon=True,
                         args=(backup_path, newname, "restore", _net_params_from_body(body))).start()
        return web.json_response({
            "success": True,
            "message": f"恢复已开始",
            "data": {"container": newname}
        }, status=202)

    async def handle_restore_progress(request):
        """GET /api/lxc/{name}/restore/{file}/progress — 轮询恢复进度（从任务文件读）"""
        name = request.match_info["name"]
        # 从 URL 提取 newname 不够直接，恢复任务的 key 是 newname（不是 backup_file）
        # 前端传 newname 作为 URL 中的 file 参数
        newname = request.match_info["file"]
        if not newname or not validate_container_name(newname):
            return web.json_response({"success": False, "error": "参数无效"}, status=400)
        task = _load_task("restore", newname)
        if not task:
            return web.json_response({"success": False, "error": "没有进行中的恢复任务"})
        return web.json_response({"success": True, "data": task})

    async def handle_clear_task(request):
        """DELETE /api/lxc/{name}/task — 清除（“知道了”）失败的恢复/创建任务；进行中的任务拒绝（409）"""
        name = request.match_info["name"]
        if not validate_container_name(name):
            return web.json_response({"success": False, "error": "容器名称格式无效"}, status=400)
        ok, status, msg = await asyncio.to_thread(clear_container_task, name)
        if not ok:
            return web.json_response({"success": False, "error": msg}, status=status)
        return web.json_response({"success": True, "message": msg})

    # ── Container Migration ──
    async def handle_migrate(request):
        """POST /api/lxc/{name}/migrate — 迁移（已禁用，请使用备份+恢复）"""
        return web.json_response({
            "success": False,
            "error": "迁移功能已禁用。如需迁移存储，请使用备份+恢复功能：将容器备份为 .zfs.xz，删除后从备份恢复至新存储位置。",
            "status": 410
        })

    # ── First-run detection ──
    async def handle_first_run(request):
        """检查是否首次运行：配置文件不存在即视为首次运行（卸载时已删除配置）"""
        is_first = not os.path.isfile(SETTINGS_FILE)
        return web.json_response({"success": True, "data": {"first_run": is_first}})

    # ── Settings ──
    async def handle_version(request):
        """返回 FnLxc 版本号"""
        return web.json_response({"success": True, "version": APP_VERSION, "data": APP_VERSION})

    async def handle_health(request):
        """健康检查接口 — fnOS 框架 class=check 阶段调用"""
        return web.json_response({"success": True, "status": "healthy", "version": APP_VERSION,
                                  "lxcfs": LXCFS_STATUS, "autostart": AUTOSTART_STATUS})

    async def handle_list_all_backups(request):
        """GET /api/backups — 扫描备份目录，返回所有容器的所有备份文件（不依赖源容器）"""
        settings = load_settings()
        backup_base = settings.get("backup_path", "/vol1/1000/lxc/bak")
        if not os.path.isdir(backup_base):
            return web.json_response({"success": True, "data": []})
        result = []
        try:
            # 只列 <备份路径>/<合法容器名>/<合法备份文件名> 的普通文件（跳过符号链接）
            for container, fn, fp, size in iter_backup_files(backup_base):
                st = os.lstat(fp)
                result.append({
                    "filename": fn,
                    "container": container,
                    "size": size,
                    "created_at": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(),
                })
        except Exception as e:
            logger.warning("扫描备份目录失败: %s", e)
        # 按时间降序（最新的在前面）
        result.sort(key=lambda x: x["created_at"], reverse=True)
        return web.json_response({"success": True, "data": result})

    async def handle_backups_summary(request):
        """GET /api/backups/summary?path=<目录> — 统计目录下合法备份文件的数量与总大小（默认当前备份路径）"""
        path = request.query.get("path") or load_settings().get("backup_path", "")
        if not isinstance(path, str) or not os.path.isabs(path) or any(c in path for c in "\r\n\0"):
            return web.json_response({"success": False, "error": "path 必须是有效的绝对路径"}, status=400)
        data = await async_call(backup_summary, os.path.normpath(path))
        return web.json_response({"success": True, "data": data})

    async def handle_backups_migrate(request):
        """POST /api/backups/migrate {from, to} — 后台把旧备份路径下的备份移到新路径（to 必须是当前备份路径）"""
        try:
            body = await request.json()
        except Exception as e:
            return web.json_response({"success": False, "error": f"无效的数据: {e}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"success": False, "error": "参数必须是 JSON 对象"}, status=400)
        ok, status, msg = await async_call(start_backup_migration, body.get("from"), body.get("to"),
                                           load_settings().get("backup_path", ""))
        if not ok:
            return web.json_response({"success": False, "error": msg}, status=status)
        logger.info("开始迁移备份: %s → %s", body.get("from"), body.get("to"))
        return web.json_response({"success": True, "message": msg}, status=202)

    async def handle_backups_migrate_progress(request):
        """GET /api/backups/migrate/progress — 读迁移任务文件"""
        return web.json_response({"success": True, "data": await async_call(backup_migration_progress)})

    async def handle_backups_migrate_dismiss(request):
        """DELETE /api/backups/migrate — 忽略（清除）已结束/被中断的迁移记录，不动任何备份文件"""
        ok, status, msg = await async_call(dismiss_backup_migration)
        if not ok:
            return web.json_response({"success": False, "error": msg}, status=status)
        return web.json_response({"success": True, "message": msg})

    async def handle_get_settings(request):
        return web.json_response({"success": True, "data": load_settings()})

    async def handle_zfs_pools(request):
        """返回所有 btrfs 存储卷（含挂载点与容量）

        接口路径沿用 /api/zfs/pools，前端无需改动。
        """
        return web.json_response({"success": True, "data": list_storage_volumes()})

    async def handle_delete_settings(request):
        """恢复出厂设置：停容器 → 删除配置文件，下次启动将进入首次运行向导"""
        try:
            # 先停止所有运行中的容器
            settings = load_settings()
            lxc_path = settings.get("lxc_path", LXC_PATH)
            if lxc_path and os.path.isdir(lxc_path):
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, _stop_containers_under_path, lxc_path)
                logger.info("恢复出厂设置：所有容器已停止")

            # 先删镜像：否则下次启动会把刚重置的设置从镜像恢复回来
            if _is_root():
                _hostenv.remove_settings_mirror()
            if os.path.isfile(SETTINGS_FILE):
                os.remove(SETTINGS_FILE)
                logger.info("配置文件已删除: %s", SETTINGS_FILE)
            return web.json_response({"success": True, "message": "设置已重置，重新加载后进入首次运行向导"})
        except Exception as e:
            logger.error("删除配置文件失败: %s", e)
            return web.json_response({"success": False, "error": f"删除配置文件失败: {e}"}, status=500)

    async def handle_put_settings(request):
        global LXC_PATH, STORAGE_IS_BTRFS, ZFS_POOL
        try:
            body = await request.json()
        except Exception as e:
            return web.json_response({"success": False, "error": f"无效的数据: {e}"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"success": False, "error": "设置必须是 JSON 对象"}, status=400)

        s = load_settings()
        app_dirs = [APP_ROOT, os.path.dirname(SETTINGS_FILE), "/var/apps/lxcmanager"]
        app_dirs.extend(os.environ[key] for key in ("TRIM_PKGVAR", "TRIM_PKGHOME", "TRIM_PKGTMP", "TRIM_PKGMETA")
                        if os.environ.get(key))
        app_dirs = [os.path.realpath(path) for path in app_dirs]
        for key in ("lxc_path", "backup_path", "cache_dir"):
            path = body.get(key, s.get(key))
            if not isinstance(path, str) or not os.path.isabs(path) or any(c in path for c in "\r\n\0"):
                return web.json_response({"success": False, "error": f"{key} 必须是有效的绝对路径"}, status=400)
            if key in body:
                # 去掉末尾斜杠、重复斜杠等，保持规范形式（设置镜像只接受 normpath 后不变的路径）
                body[key] = path = os.path.normpath(path)
            resolved = os.path.realpath(path)
            if any(resolved == app or resolved.startswith(app.rstrip("/") + "/") for app in app_dirs) or re.match(
                r"^/(?:vol[0-9]+|usr/local/apps)/@app(?:conf|data|home|temp|meta|center)/lxcmanager(?:/|$)", resolved
            ):
                return web.json_response({"success": False, "error": f"{key} 请使用应用目录以外的存储路径"}, status=400)
        # 自定义备份路径必须是已存在的可写文件夹（不自动创建）；默认 <lxc_path>/bak 仍自动创建
        backup_err = await async_call(validate_backup_path_setting,
                                      body.get("backup_path", s.get("backup_path")),
                                      body.get("lxc_path", s.get("lxc_path")))
        if backup_err:
            return web.json_response({"success": False, "error": backup_err}, status=400)
        # 本地模板路径同一套规则：默认 <lxc_path>/template 自动创建，自定义必须已存在且可写
        cache_err = await async_call(validate_cache_dir_setting,
                                     body.get("cache_dir", s.get("cache_dir")),
                                     body.get("lxc_path", s.get("lxc_path")))
        if cache_err:
            return web.json_response({"success": False, "error": cache_err}, status=400)
        # 镜像源只允许 http/https（拒绝 file:// 等，避免让 lxc-download 读宿主文件或走其他协议）
        if "lxc_mirror" in body:
            body["lxc_mirror"] = str(body["lxc_mirror"]).strip()
            mirror_err = validate_mirror_url(body["lxc_mirror"])
            if mirror_err:
                return web.json_response({"success": False, "error": mirror_err}, status=400)
        if "backup_path" in body and backup_migration_running() and \
                os.path.normpath(body["backup_path"]) != os.path.normpath(s.get("backup_path", "")):
            return web.json_response({"success": False, "error": "正在迁移备份文件，迁移完成前不能修改备份路径"}, status=409)
        old_pool = s.get("zfs_pool", "")
        new_pool = body.get("zfs_pool", "")

        # 移除不再使用的 host_interface 字段（兼容旧客户端）
        body.pop("host_interface", None)

        # 如果存储卷为空，按 lxc_path 自动识别（btrfs 卷则启用快照能力）
        if not new_pool:
            lxc_path_hint = body.get("lxc_path") or s.get("lxc_path") or ""
            if lxc_path_hint:
                fs = fs_type_of(os.path.dirname(lxc_path_hint) or "/")
                if fs == "btrfs":
                    body["zfs_pool"] = _volume_name(lxc_path_hint)
                    new_pool = body["zfs_pool"]
                    logger.info("按 lxc_path 识别存储卷=%s（btrfs）", body["zfs_pool"])
                else:
                    body["zfs_pool"] = ""
                    logger.warning("lxc_path=%s 不在 btrfs 上（%s），快照/备份不可用", lxc_path_hint, fs or "unknown")
            else:
                return web.json_response({
                    "success": False,
                    "error": "未指定 LXC 存储目录，请先设置 lxc_path"
                }, status=400)

        # 如果存储卷变化，更新全局状态
        if new_pool and new_pool != old_pool and new_pool != ZFS_POOL:
            if not _validate_zfs_pool_name(new_pool):
                return web.json_response({"success": False, "error": "存储卷名不合法"}, status=400)
            old_lxc_path = s.get("lxc_path", "")
            detect_zfs_pool(new_pool)
            logger.info("存储卷已切换: %s → %s", old_pool or "(空)", new_pool)
            # 内部会逐个 lxc-stop 旧路径下的容器（每个最多 30s），不能在事件循环里跑
            await async_call(cleanup_old_pool_datasets, old_pool, old_lxc_path)

        # 保存设置
        s = save_settings(body)

        # 同步全局路径变量（确保当前请求用到新路径）
        LXC_PATH = s.get("lxc_path", LXC_PATH)
        # 确保存储目录与顶层子卷存在
        await async_call(
            ensure_storage,
            pool=s.get("zfs_pool"),
            lxc_path=s.get("lxc_path"),
            backup_path=s.get("backup_path"),
            cache_dir=s.get("cache_dir"),
        )

        # 按最终 LXC_PATH 重新判定存储后端（只改 lxc_path 时也要让全局标志跟上）
        _fs = fs_type_of(LXC_PATH)
        STORAGE_IS_BTRFS = (_fs == "btrfs")
        ZFS_POOL = (s.get("zfs_pool") or _volume_name(LXC_PATH)) if STORAGE_IS_BTRFS else (s.get("zfs_pool") or "")
        logger.info("存储后端判定: LXC_PATH=%s fs=%s btrfs=%s pool=%s",
                    LXC_PATH, _fs or "unknown", STORAGE_IS_BTRFS, ZFS_POOL or "(空)")
        # 新路径下若已有容器（例如重装后重新选卷），补登记到 /var/lib/lxc
        await async_call(register_existing_containers)

        return web.json_response({"success": True, "data": s, "message": "设置已保存"})

    # ── System info ──
    async def handle_interfaces(request):
        return web.json_response({"success": True, "data": await asyncio.to_thread(list_interfaces)})

    async def handle_cpus(request):
        return web.json_response({"success": True, "data": get_cpu_info()})

    async def handle_stats(request):
        """系统统计：容器总数、运行数、快照数、备份数"""
        ls_r, ver_r = await asyncio.gather(
            async_run_lxc("ls", ["--fancy"], timeout=5),
            async_run_lxc("ls", ["--version"], timeout=5),
        )
        data = await asyncio.to_thread(container_stats, parse_container_states(ls_r))
        if ver_r["code"] == 0:
            data["lxc_version"] = ver_r["stdout"].strip()
        return web.json_response({"success": True, "data": data})

    # ── 宿主 LXC 软件包版本 / 升级 ──
    async def handle_lxc_version(request):
        """GET /api/system/lxc-version[?refresh=1] — 已装/候选版本；refresh=1 先 apt-get update"""
        refresh = request.query.get("refresh", "") in ("1", "true", "yes")
        try:
            data = await async_call(_lxc_package_versions, refresh)
        except Exception as e:
            logger.exception("查询 LXC 版本失败: %s", e)
            return web.json_response({"success": False, "error": f"查询 LXC 版本失败: {e}"}, status=500)
        return web.json_response({"success": True, "data": data})

    async def handle_lxc_upgrade(request):
        """POST /api/system/lxc-upgrade — 后台执行 apt-get install --only-upgrade"""
        try:
            started = start_lxc_upgrade()
        except Exception as e:
            return web.json_response({"success": False, "error": f"启动升级失败: {e}"}, status=500)
        if not started:
            return web.json_response({"success": False, "error": "已有 LXC 升级任务在进行中"}, status=409)
        logger.info("开始升级宿主 LXC 软件包")
        return web.json_response({"success": True, "message": "LXC 升级已开始"}, status=202)

    async def handle_lxc_upgrade_progress(request):
        """GET /api/system/lxc-upgrade/progress — 读任务文件"""
        task = _load_task("sysupgrade", "lxc")
        if not task:
            return web.json_response({"success": True, "data": {
                "status": "idle", "msg": "没有升级任务", "log": [], "running": _lxc_upgrade_running}})
        if task.get("status") == "running" and not _lxc_upgrade_running:
            # 任务文件说在跑，但本进程里没有升级线程：后端中途重启过，apt 结果未知
            task["status"] = "error"
            task["msg"] = "后端在升级过程中重启，升级结果未知，请点击「检查更新」确认当前版本"
        task["running"] = _lxc_upgrade_running
        return web.json_response({"success": True, "data": task})

    # ── Logs handler ──
    async def handle_logs(request):
        """返回日志文件内容（支持轮转的日志）"""
        # 优先读主日志文件，不存在则尝试最新的轮转备份
        # 顺序：主日志 → .1（最新的轮转）→ .2 …（原来这里 reverse() 了，结果一旦发生过轮转，
        # 页面显示的永远是最旧的 .N 文件）
        candidates = [LOG_FILE]
        for i in range(1, LOG_BACKUP_COUNT + 1):
            candidates.append(f"{LOG_FILE}.{i}")

        for candidate in candidates:
            # 安全校验：normpath 后必须在允许的日志目录下，防止路径穿越
            real_candidate = os.path.normpath(candidate)
            real_log_dir = os.path.normpath(os.path.dirname(LOG_FILE))
            if not real_candidate.startswith(real_log_dir + os.sep) and real_candidate != real_log_dir:
                continue
            if os.path.exists(candidate):
                try:
                    with open(candidate) as f:
                        lines = f.readlines()
                    return web.json_response({'success': True, 'data': lines[-500:], 'total': len(lines)})
                except Exception:
                    pass
        return web.json_response({'success': True, 'data': [], 'msg': '日志文件不存在'})

    # ── Routes ──
    GW = GATEWAY_PREFIX

    def setup_routes(app):
        api_routes = [
            # Specific routes FIRST (before generic {action})
            ("GET", "/api/lxc/list", handle_list),
            # 必须注册在 /api/lxc/{name} 之前（aiohttp 按注册顺序匹配）
            ("GET", "/api/lxc/metrics", handle_metrics_all),
            ("GET", "/api/lxc/templates", handle_templates),
            ("GET", "/api/lxc/templates/{distro}/versions", handle_template_versions),
            # Proxmox 模板源
            ("GET",  "/api/templates/proxmox",  handle_proxmox_templates),
            ("POST", "/api/templates/proxmox/download", handle_proxmox_download),
            ("GET",  "/api/templates/cached",    handle_cached_templates),
            ("POST", "/api/lxc/create/from-proxmox", handle_create_from_proxmox),
            ("POST", "/api/lxc/create", handle_create),
            ("POST", "/api/lxc/create/copy", handle_copy),
            ("POST", "/api/lxc/create/from-snapshot", handle_create_from_snapshot),
            ("POST", "/api/lxc/create/from-backup", handle_create_from_backup),
            ("GET", "/api/lxc/{name}/info", handle_info),
            ("GET", "/api/lxc/{name}/metrics", handle_metrics),
            ("GET", "/api/lxc/{name}/config", handle_config_get),
            ("PUT", "/api/lxc/{name}/config", handle_config_update),
            ("GET", "/api/lxc/{name}/snapshots", handle_snapshots),
            ("POST", "/api/lxc/{name}/snapshot", handle_create_snapshot),
            ("DELETE", "/api/lxc/{name}/snapshot/{snap}", handle_delete_snapshot),
            ("POST", "/api/lxc/{name}/snapshot/{snap}/restore", handle_restore_snapshot),
            ("GET", "/api/lxc/{name}/backups", handle_list_backups),
            ("POST", "/api/lxc/{name}/backup", handle_create_backup),
            ("GET", "/api/lxc/{name}/backup/progress", handle_backup_progress),
            ("DELETE", "/api/lxc/{name}/backup/{file}", handle_delete_backup),
            ("POST", "/api/lxc/{name}/backup/{file}/restore", handle_restore_backup),
            ("GET", "/api/lxc/{name}/restore/{file}/progress", handle_restore_progress),
            ("GET", "/api/lxc/create/{name}/progress", handle_create_progress),
            ("DELETE", "/api/lxc/{name}/task", handle_clear_task),
            ("POST", "/api/lxc/{name}/migrate", handle_migrate),
            ("PUT", "/api/lxc/{name}/description", handle_set_description),
            ("DELETE", "/api/lxc/{name}/description", handle_del_description),
            ("PUT", "/api/lxc/{name}/autostart", handle_set_autostart),
            ("PUT", "/api/lxc/{name}/devices", handle_set_devices),
            ("PUT", "/api/lxc/{name}/nesting", handle_set_nesting),
            ("GET", "/api/lxc/{name}/processes", handle_container_processes),
            ("GET", "/api/system/devices", handle_system_devices),
            ("PUT", "/api/lxc/{name}/mac", handle_set_mac),
            ("PUT", "/api/lxc/{name}/order", handle_set_order),
            ("PUT", "/api/lxc/{name}/limits", handle_set_limits),
            ("GET", "/api/lxc/{name}", handle_get),
            ("DELETE", "/api/lxc/{name}", handle_delete),
            # Generic state action LAST — keep specific routes above this line
            ("POST", "/api/lxc/{name}/{action}", handle_state_action),
            # Terminal WebSocket (must come before generic {action} for GET)
            ("GET", "/api/lxc/{name}/terminal", handle_terminal),
            # System routes
            ("GET", "/api/version", handle_version),
            ("GET", "/api/health", handle_health),
            ("GET", "/api/backups", handle_list_all_backups),
            ("GET", "/api/backups/summary", handle_backups_summary),
            ("POST", "/api/backups/migrate", handle_backups_migrate),
            ("DELETE", "/api/backups/migrate", handle_backups_migrate_dismiss),
            ("GET", "/api/backups/migrate/progress", handle_backups_migrate_progress),
            ("GET", "/api/first-run", handle_first_run),
            ("GET", "/api/settings", handle_get_settings),
            ("PUT", "/api/settings", handle_put_settings),
            ("DELETE", "/api/settings", handle_delete_settings),
            ("GET", "/api/zfs/pools", handle_zfs_pools),
            ("GET", "/api/interfaces", handle_interfaces),
            ("GET", "/api/cpus", handle_cpus),
            ("GET", "/api/stats", handle_stats),
            ("GET", "/api/logs", handle_logs),
            # 宿主 LXC 软件包查看 / 升级
            ("GET", "/api/system/lxc-version", handle_lxc_version),
            ("POST", "/api/system/lxc-upgrade", handle_lxc_upgrade),
            ("GET", "/api/system/lxc-upgrade/progress", handle_lxc_upgrade_progress),
        ]
        for method, path, handler in api_routes:
            app.router.add_route(method, path, handler)
            app.router.add_route(method, GW + path, handler)

        # Static files
        app.router.add_get(GW, handle_index)
        app.router.add_get(GW + "/", handle_index)
        app.router.add_get(GW + "/{filename:.*}", handle_static)

# ══════════════════════════════════════════════════
# Entry point
# ══════════════════════════════════════════════════

LXCFS_STATUS = {"checked": False}
LXCFS_HOOK = "/usr/share/lxc/config/common.conf.d/00-lxcfs.conf"


def _systemctl(*args, timeout=30):
    try:
        r = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def ensure_lxcfs():
    """确保宿主 lxcfs 在运行并开机自启。

    lxcfs 让容器里的 free/top//proc/meminfo/uptime 显示容器自己的配额，而不是宿主的。
    安装时只装了 lxcfs 包；fnOS 上服务可能没有被启用或没有启动，这里在后端启动时兜底。
    已在运行的容器要重启后才会挂上 lxcfs。
    """
    status = {"checked": True, "installed": bool(shutil.which("lxcfs")),
              "hook": os.path.isfile(LXCFS_HOOK), "active": False, "enabled": False, "error": ""}
    if not status["installed"] or not shutil.which("systemctl"):
        status["error"] = "未安装 lxcfs" if not status["installed"] else "没有 systemctl"
        LXCFS_STATUS.update(status)
        logger.warning("lxcfs 检查: %s", status["error"])
        return status
    status["active"] = _systemctl("is-active", "--quiet", "lxcfs")[0] == 0
    status["enabled"] = _systemctl("is-enabled", "--quiet", "lxcfs")[0] == 0
    if not (status["active"] and status["enabled"]):
        logger.info("lxcfs 未运行或未开机自启（active=%s enabled=%s），正在启用", status["active"], status["enabled"])
        rc, out, err = _systemctl("enable", "--now", "lxcfs", timeout=60)
        status["active"] = _systemctl("is-active", "--quiet", "lxcfs")[0] == 0
        status["enabled"] = _systemctl("is-enabled", "--quiet", "lxcfs")[0] == 0
        if not status["active"]:
            _, st_out, _ = _systemctl("status", "lxcfs", "--no-pager", "-l", "-n", "15")
            status["error"] = (err or st_out or "启动失败")[-600:]
            logger.warning("lxcfs 启动失败: %s\n%s", err, st_out[-1500:])
        else:
            logger.info("lxcfs 已启动并设为开机自启；已在运行的容器重启后生效")
    if not status["hook"]:
        logger.warning("缺少 %s，容器不会挂载 lxcfs", LXCFS_HOOK)
    LXCFS_STATUS.update(status)
    logger.info("lxcfs 状态: %s", status)
    return status


AUTOSTART_MARKER = "/run/lxcmanager-autostart.bootid"
AUTOSTART_MAX_UPTIME = 30 * 60      # 开机超过 30 分钟才首次启动后端（如中途安装/升级），不再补启动
AUTOSTART_STATUS = {"checked": False}


def _read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _host_uptime():
    try:
        return float(_read_text("/proc/uptime").split()[0])
    except (IndexError, ValueError):
        return None


def autostart_candidates():
    """LXC_PATH 下设置了 lxc.start.auto = 1 的容器，按 lxc.start.order 降序（与 lxc-autostart 一致）。
    返回 [(name, delay_seconds)]。"""
    found = []
    try:
        names = sorted(os.listdir(LXC_PATH))
    except OSError as e:
        logger.warning("开机自启: 扫描 %s 失败: %s", LXC_PATH, e)
        return found
    for name in names:
        if not validate_container_name(name):
            continue
        cfg = os.path.join(LXC_PATH, name, "config")
        if not os.path.isfile(cfg):
            continue
        auto, order, delay = False, 0, 0
        try:
            with open(cfg) as f:
                for line in f:
                    key, sep, val = line.partition("=")
                    if not sep:
                        continue
                    key, val = key.strip(), val.strip()
                    if key == "lxc.start.auto":
                        auto = val.lower() in ("1", "yes", "true")
                    elif key == "lxc.start.order":
                        order = parse_int(val, 0)
                    elif key == "lxc.start.delay":
                        delay = max(0, min(parse_int(val, 0), 300))
        except OSError as e:
            logger.warning("开机自启: 读取 %s 失败: %s", cfg, e)
            continue
        if auto:
            found.append((order, name, delay))
    found.sort(key=lambda x: (-x[0], x[1]))
    return [(name, delay) for _, name, delay in found]


def autostart_containers_on_boot(force=False):
    """开机后由后端启动 lxc.start.auto = 1 的容器。

    Debian 的 lxc.service 在开机早期执行 lxc-autostart，此时 fnOS 存储空间（/volN）往往还没挂载，
    /var/lib/lxc 下指向存储卷的符号链接是断的，lxc-autostart 找不到任何容器，自启静默失效；
    而且那条路径也不会给直通的核显补 ACL。这里在后端启动（存储卷已可用）时补做一次。

    每次开机只做一次：用 /run（tmpfs，重启清空）里记录的 boot_id 判断，
    这样同一次开机内重启/升级应用不会把用户手动停掉的容器又拉起来。
    """
    status = {"checked": True, "boot_id": "", "skipped": "", "started": [], "already_running": [],
              "failed": {}}
    boot_id = _read_text("/proc/sys/kernel/random/boot_id")
    status["boot_id"] = boot_id
    if not force:
        if boot_id and _read_text(AUTOSTART_MARKER) == boot_id:
            status["skipped"] = "本次开机已处理过"
            AUTOSTART_STATUS.update(status)
            logger.info("开机自启: 本次开机已处理过，跳过")
            return status
        uptime = _host_uptime()
        if uptime is not None and uptime > AUTOSTART_MAX_UPTIME:
            status["skipped"] = f"宿主已运行 {int(uptime)} 秒，不是开机阶段"
            logger.info("开机自启: %s，跳过（不拉起手动停止的容器）", status["skipped"])
            _write_autostart_marker(boot_id)
            AUTOSTART_STATUS.update(status)
            return status
    _write_autostart_marker(boot_id)

    try:
        busy = {n for n, t in (list_container_tasks() or {}).items() if t.get("status") == "running"}
    except Exception:
        busy = set()
    candidates = autostart_candidates()
    logger.info("开机自启: 候选容器 %s", ", ".join(n for n, _ in candidates) or "(无)")
    for name, delay in candidates:
        if name in busy:
            status["failed"][name] = "有进行中的任务"
            continue
        if _container_running(name):
            status["already_running"].append(name)
            continue
        try:
            apply_container_gpu_acl(name)
        except Exception as e:
            logger.warning("开机自启: %s 补核显授权失败: %s", name, e)
        r = run_lxc("start", ["-d", "-n", name], timeout=60)
        if r.get("code") == 0:
            status["started"].append(name)
            logger.info("开机自启: 已启动 %s", name)
            if delay:
                time.sleep(delay)
        else:
            err = (r.get("stderr") or r.get("stdout") or "启动失败").strip()[-600:]
            status["failed"][name] = err
            logger.warning("开机自启: 启动 %s 失败: %s", name, err)
    AUTOSTART_STATUS.update(status)
    return status


def _write_autostart_marker(boot_id):
    if not boot_id:
        return
    try:
        with open(AUTOSTART_MARKER, "w") as f:
            f.write(boot_id + "\n")
    except OSError as e:
        logger.warning("开机自启: 写入 %s 失败: %s", AUTOSTART_MARKER, e)


def _autostart_in_background():
    def _run():
        try:
            autostart_containers_on_boot()
        except Exception as e:
            logger.warning("开机自启失败: %s", e)
    threading.Thread(target=_run, name="lxc-autostart", daemon=True).start()


def main():
    logger.info("FnLxc v2 后端启动中...")
    logger.info("Socket: %s", SOCKET_PATH)
    logger.info("UI Dir: %s", UI_DIR)
    # 初始化存储后端状态（btrfs 子卷 / 普通目录）
    try:
        detect_zfs_pool(_CFG_POOL)
    except Exception as e:
        logger.warning("存储后端探测失败: %s", e)
    try:
        sync_settings_mirror()
    except Exception as e:
        logger.warning("同步设置镜像失败: %s", e)
    try:
        register_existing_containers()
    except Exception as e:
        logger.warning("登记已有容器失败: %s", e)
    try:
        mark_interrupted_container_tasks()
    except Exception as e:
        logger.warning("检查未完成的恢复任务失败: %s", e)
    try:
        mark_interrupted_backup_migration()
    except Exception as e:
        logger.warning("检查未完成的备份迁移失败: %s", e)
    if _is_root():
        try:
            ensure_lxcfs()
        except Exception as e:
            logger.warning("检查 lxcfs 失败: %s", e)
        try:
            apply_all_gpu_acls()
        except Exception as e:
            logger.warning("补齐核显授权失败: %s", e)
        _autostart_in_background()

    if HAS_AIOHTTP:
        server_app = web.Application(middlewares=[admin_guard_middleware])
        setup_routes(server_app)

        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)
        os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)

        runner = web.AppRunner(server_app)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner.setup())

        site = web.UnixSite(runner, SOCKET_PATH)
        # bind 期间收紧 umask，socket 一创建就不是全局可连；随后固定为 0660 root:root
        old_umask = os.umask(0o117)
        try:
            loop.run_until_complete(site.start())
        finally:
            os.umask(old_umask)
        secure_socket_permissions(SOCKET_PATH)

        logger.info("FnLxc v2 后端就绪 (aiohttp, socket: %s)", SOCKET_PATH)
        loop.run_forever()
    else:
        logger.warning("aiohttp 未安装，回退 stdlib HTTP server")
        def wsgi_app(environ, start_response):
            path = environ.get("PATH_INFO", "")
            method = environ.get("REQUEST_METHOD", "GET")
            response_data = b'{"error":"not found"}'
            status = "404 Not Found"
            headers = [("Content-Type", "application/json")]
            # 与 aiohttp 路径相同的管理员校验（WSGI 把请求头放在 HTTP_* 键里）
            req_headers = {k[5:].replace("_", "-"): v for k, v in environ.items() if k.startswith("HTTP_")}
            if admin_guard_denies(path, req_headers):
                start_response("403 Forbidden", headers)
                return [json.dumps({"success": False, "error": ADMIN_ONLY_MSG}, ensure_ascii=False).encode()]

            if path in ("/", GATEWAY_PREFIX, GATEWAY_PREFIX + "/"):
                ui_idx = os.path.join(UI_DIR, "index.html")
                if os.path.isfile(ui_idx):
                    with open(ui_idx, "rb") as f:
                        response_data = f.read()
                    headers = [("Content-Type", "text/html; charset=utf-8")]
                    status = "200 OK"
            elif path.startswith(GATEWAY_PREFIX + "/api/") or path.startswith("/api/"):
                # Strip gateway prefix
                api_path = path[len(GATEWAY_PREFIX):] if path.startswith(GATEWAY_PREFIX) else path

                if api_path == "/api/lxc/list" and method == "GET":
                    response_data = json.dumps({"success": True, "data": list_containers()}).encode()
                    status = "200 OK"
                elif api_path == "/api/first-run" and method == "GET":
                    is_first = not os.path.isfile(SETTINGS_FILE)
                    response_data = json.dumps({"success": True, "data": {"first_run": is_first}}).encode()
                    status = "200 OK"
                elif api_path == "/api/stats" and method == "GET":
                    rows = parse_container_states(run_lxc("ls", ["--fancy"], timeout=5))
                    response_data = json.dumps({"success": True, "data": container_stats(rows)}).encode()
                    status = "200 OK"
                elif api_path == "/api/interfaces" and method == "GET":
                    response_data = json.dumps({"success": True, "data": list_interfaces()}).encode()
                    status = "200 OK"
                elif api_path == "/api/cpus" and method == "GET":
                    response_data = json.dumps({"success": True, "data": get_cpu_info()}).encode()
                    status = "200 OK"
                elif api_path == "/api/settings" and method == "GET":
                    response_data = json.dumps({"success": True, "data": load_settings()}).encode()
                    status = "200 OK"
                elif api_path == "/api/zfs/pools" and method == "GET":
                    response_data = json.dumps({"success": True, "data": list_storage_volumes()}).encode()
                    status = "200 OK"
                elif re.fullmatch(r"/api/lxc/[^/]+/metrics", api_path) and method == "GET":
                    name = api_path.split("/")[-2]
                    if not validate_container_name(name):
                        sample, error, status = None, "容器名称格式无效", "400 Bad Request"
                    else:
                        sample, error = collect_container_metrics(name)
                        status = "200 OK" if sample is not None else "404 Not Found"
                    data = {"success": True, "data": sample} if sample is not None else {"success": False, "error": error}
                    response_data = json.dumps(data).encode()
                    headers.append(("Cache-Control", "no-store"))
                elif re.match(r"/api/lxc/[^/]+$", api_path) and method == "GET":
                    name = api_path.split("/")[-1]
                    found = get_container_summary(name) if validate_container_name(name) else None
                    if found:
                        response_data = json.dumps({"success": True, "data": found}).encode()
                    else:
                        response_data = json.dumps({"success": False, "error": f"容器 {name} 未找到"}).encode()
                        status = "404 Not Found"
                else:
                    response_data = json.dumps({"success": False, "error": f"stdlib 回退不支持: {method} {api_path}"}).encode()
                    status = "501 Not Implemented"

            start_response(status, headers)
            return [response_data]

        class ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
            daemon_threads = True

        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)
        os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)

        import socket as sock_mod
        server = ThreadedWSGIServer(SOCKET_PATH, make_server("", 0, wsgi_app).RequestHandlerClass, bind_and_activate=False)
        server.socket = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
        old_umask = os.umask(0o117)
        try:
            server.server_bind()
        finally:
            os.umask(old_umask)
        server.server_activate()
        secure_socket_permissions(SOCKET_PATH)
        logger.info("FnLxc v2 后端就绪 (stdlib, socket: %s)", SOCKET_PATH)
        server.serve_forever()

if __name__ == "__main__":
    main()
