"""Check access to registered local paths without reading file contents or scanning trees."""
from datetime import datetime, timezone
import os
from pathlib import Path
import stat


def probe_path(value, kind=None):
    path = Path(value)
    try:
        mode = path.stat().st_mode
        if kind in (None, 'directory') and stat.S_ISDIR(mode):
            with os.scandir(path) as entries:
                next(entries, None)
        elif kind in (None, 'file') and stat.S_ISREG(mode):
            # O_NONBLOCK also prevents hanging if a file is replaced by a pipe.
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    return '路径不是普通文件'
            finally:
                os.close(descriptor)
        else:
            return '实际路径类型与资料类型不一致' if kind else '路径不是普通文件或文件夹'
        return None
    except FileNotFoundError:
        message = '找不到该路径，请确认文件存在或共享存储已挂载'
    except PermissionError:
        message = '没有读取权限，请检查本机账户的访问权限'
    except ValueError:
        message = '路径格式无效，请检查路径'
    except OSError:
        message = '无法访问该路径，请检查存储连接'
    return message


def check_path(path, kind=None):
    message = probe_path(path, kind)
    return {'accessible': message is None, 'message': message,
            'checkedAt': datetime.now(timezone.utc).isoformat()}
