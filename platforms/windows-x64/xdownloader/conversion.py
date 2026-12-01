"""使用随应用内嵌的 FFmpeg 转换，不查找或依赖电脑上的 FFmpeg。"""
from __future__ import annotations

import subprocess
import tempfile
import re
import sys
import threading
import time
from pathlib import Path

from PIL import Image
from .core import DownloadError

_slot = threading.Semaphore(1)


def ffmpeg_path():
    base = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1] / "third_party"
    path = base / "ffmpeg" / "ffmpeg.exe"
    if not path.is_file():
        raise DownloadError("converter_missing", "内嵌 FFmpeg 组件缺失，请重新解压完整程序")
    return path


def _run(arguments, stop, timeout=600):
    while True:
        if stop.is_set():
            raise DownloadError('interrupted', '任务已停止')
        if _run_once(arguments, stop, timeout):
            return


def _run_once(arguments, stop, timeout):
    with tempfile.TemporaryFile() as errors:
        return _run_process(arguments, stop, timeout, errors)


def _run_process(arguments, stop, timeout, errors):
    process = subprocess.Popen([str(ffmpeg_path()), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *arguments],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.monotonic() + timeout if timeout else float('inf')
    try:
        while process.poll() is None:
            if getattr(stop, 'is_paused', lambda: False)():
                # 先终止转换/合并进程再等待，恢复时只重做本地处理，不重下源文件。
                return False
            if stop.wait(0.15):
                raise DownloadError("interrupted", "GIF 转换已暂停，下次启动可恢复")
            if time.monotonic() > deadline:
                raise DownloadError("conversion_timeout", "GIF 转换超过 10 分钟，源文件已保留，可重试")
        if process.returncode:
            errors.seek(0, 2)
            errors.seek(max(0, errors.tell() - 4096))
            detail = errors.read().decode('utf-8', 'replace').strip()
            # FFmpeg 仅处理本地文件；仍移除诊断中可能出现的远程地址及参数。
            detail = re.sub(r'https?://\S+', '[远程地址已省略]', detail)
            detail = re.sub(r'(?i)(auth_token|ct0|authorization|cookie|token|password)\s*[:=]\s*\S+', r'\1=[已省略]', detail)
            raise DownloadError("conversion_failed", f"FFmpeg 文件处理失败（退出码 {process.returncode}）").with_context(
                evidence='FFmpeg：' + (detail or '进程未输出错误文本'))
        return True
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def convert_mp4_to_gif(source: Path, target: Path, stop):
    while not _slot.acquire(timeout=0.15):
        if stop.is_set():
            raise DownloadError("interrupted", "GIF 转换已暂停，下次启动可恢复")
    palette = target.with_name(target.name + ".palette.png")
    try:
        if stop.is_set():
            raise DownloadError("interrupted", "GIF 转换已暂停，下次启动可恢复")
        # 两遍处理避免把全部视频帧同时缓存；保持原尺寸与时间戳，GIF 无限循环。
        source_args = ["-protocol_whitelist", "file,pipe", "-threads", "2", "-i", str(source)]
        _run([*source_args, "-filter_threads", "1", "-vf", "palettegen", "-frames:v", "1", str(palette)], stop)
        _run([*source_args, "-i", str(palette), "-filter_complex_threads", "1", "-lavfi", "paletteuse",
              "-an", "-fps_mode", "passthrough", "-loop", "0", "-f", "gif", str(target)], stop)
        with Image.open(target) as gif:
            if gif.format != "GIF":
                raise DownloadError("conversion_invalid", "转换输出不是有效 GIF")
            for frame in range(gif.n_frames):
                if stop.is_set():
                    raise DownloadError("interrupted", "GIF 转换已暂停，下次启动可恢复")
                gif.seek(frame)
                gif.load()
    finally:
        try:
            palette.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            _slot.release()
