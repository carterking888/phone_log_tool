# -*- coding: utf-8 -*-
"""实时保存：日志边抓边追加落盘。

与一次性导出（api.save_logs）的区别：
- 这里**全程持有文件句柄**，每批写完就 flush，程序被强杀/设备掉线也不丢已落盘的部分；
- 写哪些行由前端决定：前端把"当前过滤结果"里的新增行喂进来，
  所以"只保存过滤之后的日志"天然成立；
- 不做缓存累积，内存占用恒定。

对外以 Api 的方法形式暴露（install_live_save 把方法挂到 Api 类上），
前端调用：live_save_start / live_save_append / live_save_stop / live_save_status。
"""
import os
import threading
import zipfile

CSV_HEADER = ["time", "level", "pid", "tid", "tag", "msg"]


def _csv_cell(v):
    s = "" if v is None else str(v)
    if any(c in s for c in (",", '"', "\n", "\r")):
        return '"' + s.replace('"', '""') + '"'
    return s


class LiveSaver:
    """单文件实时写入器（同一时刻只允许一个会话）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._fp = None
        self.path = ""
        self.fmt = "txt"
        self.with_ts = True
        self.with_ids = True
        self.total = 0
        self.error = ""

    # ------------------------------------------------------------ 生命周期
    def start(self, path, fmt="txt", with_ts=True, with_ids=True):
        self.stop()
        path = os.path.abspath(os.path.expanduser(str(path or "")))
        if not path:
            return {"ok": False, "error": "未指定保存路径"}
        fmt = (fmt or "txt").lower().lstrip(".")
        if fmt not in ("txt", "csv", "log"):
            fmt = "txt"
        try:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            # 首次以 w 建文件（用户在保存对话框里已确认过覆盖），之后全程追加写
            fp = open(path, "w", encoding="utf-8", newline="")
            if fmt == "csv":
                fp.write("\ufeff")  # BOM：Excel 打开中文不乱码
                fp.write(",".join(CSV_HEADER) + "\r\n")
            fp.flush()
        except Exception as e:  # noqa: BLE001
            self.error = "%s: %s" % (type(e).__name__, e)
            return {"ok": False, "error": self.error}
        with self._lock:
            self._fp = fp
            self.path = path
            self.fmt = fmt
            self.with_ts = bool(with_ts)
            self.with_ids = bool(with_ids)
            self.total = 0
            self.error = ""
        return {"ok": True, "path": path, "format": fmt}

    def stop(self, zip_it=False):
        with self._lock:
            fp = self._fp
            self._fp = None
            path = self.path
            total = self.total
        if fp is None:
            return {"ok": True, "path": path, "total": total, "active": False}
        try:
            fp.flush()
            fp.close()
        except Exception:  # noqa: BLE001
            pass
        zip_path = ""
        if zip_it and path and os.path.isfile(path):
            try:
                zip_path = os.path.splitext(path)[0] + ".zip"
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
                    z.write(path, os.path.basename(path))
            except Exception as e:  # noqa: BLE001
                zip_path = ""
                self.error = "压缩失败：%s" % e
        return {"ok": True, "path": path, "total": total,
                "zip": zip_path, "active": False}

    # ------------------------------------------------------------ 写入
    def _fmt_line(self, l):
        t = str(l.get("time") or "")
        level = str(l.get("level") or "")
        pid = l.get("pid") or ""
        tid = l.get("tid") or ""
        tag = str(l.get("tag") or "")
        msg = str(l.get("msg") or "")
        if self.fmt == "csv":
            return ",".join(_csv_cell(x) for x in (t, level, pid, tid, tag, msg))
        if self.fmt == "log":
            # 贴近 logcat -v threadtime 原貌，方便再喂给其他分析工具
            return "%s %5s %5s %s %s: %s" % (t, pid, tid, level or "I", tag, msg)
        parts = []
        if self.with_ts and t:
            parts.append(t)
        if self.with_ids:
            parts.append("%s-%s" % (pid, tid))
        if level:
            parts.append(level)
        head = " ".join([p for p in parts if p])
        body = (tag + ": " if tag else "") + msg
        return (head + "  " + body) if head else body

    def append(self, lines):
        if not lines:
            return {"ok": True, "count": 0, "total": self.total,
                    "active": self._fp is not None}
        with self._lock:
            fp = self._fp
            if fp is None:
                return {"ok": False, "error": "实时保存未开启", "active": False}
            nl = "\r\n" if self.fmt == "csv" else "\n"
            try:
                fp.write("".join(self._fmt_line(l) + nl for l in lines))
                fp.flush()  # 立即落盘：崩溃/断线也只丢没写进来的那一批
            except Exception as e:  # noqa: BLE001
                self.error = "%s: %s" % (type(e).__name__, e)
                try:
                    fp.close()
                except Exception:  # noqa: BLE001
                    pass
                self._fp = None
                return {"ok": False, "error": self.error, "active": False}
            self.total += len(lines)
            return {"ok": True, "count": len(lines), "total": self.total,
                    "active": True}

    def status(self):
        size = 0
        try:
            if self.path and os.path.isfile(self.path):
                size = os.path.getsize(self.path)
        except Exception:  # noqa: BLE001
            size = 0
        return {"active": self._fp is not None, "path": self.path,
                "total": self.total, "bytes": size, "error": self.error}


def _saver(api):
    s = getattr(api, "_live_saver", None)
    if s is None:
        s = LiveSaver()
        api._live_saver = s      # 下划线开头：pywebview 不会把它当公开子对象递归扫描
    return s


def install_live_save(api_cls):
    """把 live_save_* 方法挂到 Api 类上（供 pywebview 的 js_api 暴露）。"""
    if getattr(api_cls, "_live_save_installed", False):
        return api_cls
    api_cls._live_save_installed = True

    def live_save_start(self, path, fmt="txt", with_ts=True, with_ids=True):
        return _saver(self).start(path, fmt, with_ts, with_ids)

    def live_save_append(self, lines):
        return _saver(self).append(lines or [])

    def live_save_stop(self, zip_it=False):
        return _saver(self).stop(bool(zip_it))

    def live_save_status(self):
        return _saver(self).status()

    api_cls.live_save_start = live_save_start
    api_cls.live_save_append = live_save_append
    api_cls.live_save_stop = live_save_stop
    api_cls.live_save_status = live_save_status
    return api_cls