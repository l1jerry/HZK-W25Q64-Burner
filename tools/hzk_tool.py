#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
中文字库烧写工具 —— HZK 点阵字库 → STM32F103C8T6 → W25Q64

协议与 STM32-HZK12-UART-W25Q64 固件一致：
  1) PC 发 'S'
  2) PC 发 12 字节头: b'HZK1' + u32le(大小) + u32le(CRC32)
  3) 固件擦除后回 'R'
  4) 数据包: 0xA5 + u16le(序号) + u16le(长度) + 数据 + u16le(CRC16)
     固件回 0x06,序号 表示成功；0x15,序号 表示失败重发
  5) PC 发 0x5A，固件回 'D' 表示整文件 CRC32 通过

纯标准库（ctypes + tkinter），无需 pyserial / .NET。
"""

import json
import os
import queue
import sys
import threading
import time
import ctypes
import traceback
from ctypes import wintypes
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# ----------------------------------------------------------------------------
# Win32 串口封装（ctypes，标准库）
# ----------------------------------------------------------------------------
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class DCB(ctypes.Structure):
    _fields_ = [
        ("DCBlength", wintypes.DWORD),
        ("BaudRate", wintypes.DWORD),
        ("fFlags", wintypes.DWORD),
        ("wReserved", wintypes.WORD),
        ("XonLim", wintypes.WORD),
        ("XoffLim", wintypes.WORD),
        ("ByteSize", wintypes.BYTE),
        ("Parity", wintypes.BYTE),
        ("StopBits", wintypes.BYTE),
        ("XonChar", ctypes.c_char),
        ("XoffChar", ctypes.c_char),
        ("ErrorChar", ctypes.c_char),
        ("EofChar", ctypes.c_char),
        ("EvtChar", ctypes.c_char),
        ("wReserved1", wintypes.WORD),
    ]


class COMMTIMEOUTS(ctypes.Structure):
    _fields_ = [
        ("ReadIntervalTimeout", wintypes.DWORD),
        ("ReadTotalTimeoutMultiplier", wintypes.DWORD),
        ("ReadTotalTimeoutConstant", wintypes.DWORD),
        ("WriteTotalTimeoutMultiplier", wintypes.DWORD),
        ("WriteTotalTimeoutConstant", wintypes.DWORD),
    ]


k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.HANDLE]
k32.CreateFileW.restype = wintypes.HANDLE
k32.BuildCommDCBW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(DCB)]
k32.BuildCommDCBW.restype = wintypes.BOOL
k32.SetCommState.argtypes = [wintypes.HANDLE, ctypes.POINTER(DCB)]
k32.SetCommState.restype = wintypes.BOOL
k32.SetCommTimeouts.argtypes = [wintypes.HANDLE, ctypes.POINTER(COMMTIMEOUTS)]
k32.SetCommTimeouts.restype = wintypes.BOOL
k32.PurgeComm.argtypes = [wintypes.HANDLE, wintypes.DWORD]
k32.PurgeComm.restype = wintypes.BOOL
k32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                          ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
k32.WriteFile.restype = wintypes.BOOL
k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
k32.ReadFile.restype = wintypes.BOOL
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.CloseHandle.restype = wintypes.BOOL


class SerialPort:
    def __init__(self, port, baud=115200):
        self.port = port
        self.handle = k32.CreateFileW(
            "\\\\.\\" + port, GENERIC_READ | GENERIC_WRITE, 0, None,
            OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
        if self.handle == INVALID_HANDLE_VALUE:
            raise OSError(f"打开 {port} 失败，错误码 {ctypes.get_last_error()}")

        dcb = DCB()
        dcb.DCBlength = ctypes.sizeof(DCB)
        if not k32.BuildCommDCBW(f"baud={baud} parity=N data=8 stop=1", ctypes.byref(dcb)):
            self.close()
            raise OSError("BuildCommDCB 失败")
        if not k32.SetCommState(self.handle, ctypes.byref(dcb)):
            self.close()
            raise OSError(f"SetCommState 失败，错误码 {ctypes.get_last_error()}")

        # 读: 有数据立刻返回; 写: 2 秒超时
        to = COMMTIMEOUTS(0xFFFFFFFF, 0, 0, 0, 2000)
        if not k32.SetCommTimeouts(self.handle, ctypes.byref(to)):
            self.close()
            raise OSError("SetCommTimeouts 失败")
        k32.PurgeComm(self.handle, 0x000F)  # 清收发缓冲

    def write(self, data: bytes):
        n = wintypes.DWORD(0)
        buf = ctypes.create_string_buffer(data, len(data))
        if not k32.WriteFile(self.handle, buf, len(data), ctypes.byref(n), None) \
                or n.value != len(data):
            raise OSError(f"串口写入失败，错误码 {ctypes.get_last_error()}")

    def read_some(self, maxlen=256) -> bytes:
        buf = ctypes.create_string_buffer(maxlen)
        n = wintypes.DWORD(0)
        if not k32.ReadFile(self.handle, buf, maxlen, ctypes.byref(n), None):
            err = ctypes.get_last_error()
            if err == 0:
                return b""
            raise OSError(f"串口读取失败，错误码 {err}")
        return buf.raw[:n.value]

    def purge_rx(self):
        k32.PurgeComm(self.handle, 0x0008)  # PURGE_RXCLEAR

    def read_exact(self, count, timeout):
        data = bytearray()
        start = time.monotonic()
        while len(data) < count:
            if time.monotonic() - start > timeout:
                raise TimeoutError(
                    f"接收超时: 需要 {count} 字节，只收到 {len(data)} 字节")
            chunk = self.read_some(count - len(data))
            if chunk:
                data += chunk
            else:
                time.sleep(0.001)
        return bytes(data)

    def close(self):
        if getattr(self, "handle", None) not in (None, INVALID_HANDLE_VALUE):
            k32.CloseHandle(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ----------------------------------------------------------------------------
# 协议校验
# ----------------------------------------------------------------------------
def crc16_ccitt(data: bytes, crc: int = 0xFFFF) -> int:
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def crc32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xEDB88320 if crc & 1 else crc >> 1
    return crc ^ 0xFFFFFFFF


def list_ports():
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             r"HARDWARE\DEVICEMAP\SERIALCOMM")
        ports, i = [], 0
        while True:
            try:
                name, value, _ = winreg.EnumValue(key, i)
                ports.append((value, name))
                i += 1
            except OSError:
                break
        return ports
    except OSError:
        return []



APP_TITLE = "中文字库烧写工具"
CHUNK = 128
MAX_RETRY = 5
BAUDS = ["9600", "19200", "38400", "57600", "115200", "230400"]
DEFAULT_BAUD = "115200"
DEFAULT_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "font", "HZK12")
CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".hzk_tool.json")

C_BG = "#f4f5f7"
C_CARD = "#ffffff"
C_TEXT = "#1f2329"
C_SUB = "#6b7280"
C_ACCENT = "#2563eb"
C_OK = "#15803d"
C_ERR = "#b91c1c"
C_WARN = "#b45309"


class BurnError(Exception):
    pass


class BurnCancelled(Exception):
    pass


# ----------------------------------------------------------------------------
# 烧写线程：只做串口与协议，不含任何界面操作
# ----------------------------------------------------------------------------
def burn_worker(port, path, baud, emit, stop_evt):
    data = open(path, "rb").read()
    total = len(data)
    if total == 0:
        raise BurnError("文件为空")
    if total > 8 * 1024 * 1024:
        raise BurnError("文件超过 8MB，固件会拒绝")
    digest = crc32(data)

    emit("log", ("info", f"文件: {path}"))
    emit("log", ("info", f"大小: {total:,} 字节    CRC32: 0x{digest:08X}"))
    if total % 24:
        emit("log", ("warn", "提示: 大小不是 24 的整数倍，可能不是 12×12 点阵字库"))
    else:
        emit("log", ("info", f"按 12×12 点阵计算: {total // 24:,} 个字模"))

    with SerialPort(port, baud) as sp:
        emit("log", ("info", f"串口 {port} @ {baud} 8N1 已打开，等待 STM32 …"))
        sp.purge_rx()
        sp.write(b"S")

        header = b"HZK1" + total.to_bytes(4, "little") + digest.to_bytes(4, "little")
        sp.write(header)
        emit("log", ("info", "已发送文件头，等待擦除完成（约 2~5 秒）…"))

        ready = sp.read_exact(1, 60)
        if ready == b"E":
            raise BurnError("STM32 拒绝了这个文件（大小/格式错误或超出容量）")
        if ready != b"R":
            raise BurnError(f"STM32 未准备好，收到 0x{ready[0]:02X}\n"
                            f"请检查：固件是否烧入、TX/RX 是否交叉、是否共地、波特率是否一致")

        seq = 0
        offset = 0
        start = time.monotonic()
        emit("progress", (0, total, 0.0))

        while offset < total:
            if stop_evt.is_set():
                raise BurnCancelled()

            n = min(CHUNK, total - offset)
            payload = data[offset:offset + n]
            crc = crc16_ccitt(bytes([seq & 0xFF, seq >> 8, n & 0xFF, n >> 8]) + payload)
            packet = (bytes([0xA5, seq & 0xFF, seq >> 8, n & 0xFF, n >> 8])
                      + payload + bytes([crc & 0xFF, crc >> 8]))

            acked = False
            last = None
            for attempt in range(1, MAX_RETRY + 1):
                if stop_evt.is_set():
                    raise BurnCancelled()
                if attempt > 1:
                    sp.purge_rx()
                sp.write(packet)
                try:
                    reply = sp.read_exact(3, 5)
                except TimeoutError:
                    last = "超时"
                    emit("log", ("warn", f"包 {seq} 应答超时，重试 {attempt}/{MAX_RETRY}"))
                    continue

                code, ack_seq = reply[0], reply[1] | (reply[2] << 8)
                if code == 0x06 and ack_seq == seq:
                    acked = True
                    break
                last = f"0x{code:02X}"
                if code == 0x45:
                    raise BurnError("STM32 中止了传输（收到 'E'），请复位后重试")
                if code == 0x15:
                    emit("log", ("warn", f"包 {seq} 校验失败，重试 {attempt}/{MAX_RETRY}"))
                elif code == 0x06:
                    emit("log", ("warn", f"包 {seq} 收到上一包的迟到 ACK，重试 {attempt}/{MAX_RETRY}"))
                else:
                    emit("log", ("warn", f"包 {seq} 异常应答 0x{code:02X}，重试 {attempt}/{MAX_RETRY}"))

            if not acked:
                raise BurnError(f"数据包 {seq} 连续 {MAX_RETRY} 次失败（最后应答 {last}）")

            offset += n
            seq = (seq + 1) & 0xFFFF
            elapsed = time.monotonic() - start
            speed = offset / elapsed / 1024 if elapsed > 0 else 0.0
            emit("progress", (offset, total, speed))

        emit("log", ("info", "数据发送完成，请求整文件 CRC32 校验 …"))
        sp.purge_rx()
        sp.write(b"\x5A")
        result = sp.read_exact(1, 30)
        if result == b"D":
            emit("log", ("ok", f"成功：STM32 已确认整文件 CRC32 0x{digest:08X}"))
            emit("done", digest)
        elif result == b"E":
            raise BurnError("整文件 CRC32 校验失败，字库不完整，请重烧")
        else:
            raise BurnError(f"未知结束应答 0x{result[0]:02X}")


# ----------------------------------------------------------------------------
# 界面
# ----------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = 860, 640
        self.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+6")
        self.minsize(820, 560)
        self.configure(bg=C_BG)
        self._init_style()

        self.q = queue.Queue()
        self.worker = None
        self.stop_evt = threading.Event()
        self.t0 = 0.0

        self.var_port = tk.StringVar()
        self.var_baud = tk.StringVar(value=DEFAULT_BAUD)
        self.var_file = tk.StringVar()
        self.var_info = tk.StringVar(value="尚未选择文件")
        self.var_status = tk.StringVar(value="就绪")

        self._build()
        self._load_cfg()
        self.refresh_ports()
        self.after(100, self._poll)

    # ---------------- 样式 ----------------
    def _init_style(self):
        f = ("Microsoft YaHei UI", 9)
        st = ttk.Style(self)
        try:
            st.theme_use("vista")
        except tk.TclError:
            st.theme_use("clam")
        st.configure(".", font=f, background=C_BG, foreground=C_TEXT)
        st.configure("Card.TFrame", background=C_CARD)
        st.configure("Card.TLabel", background=C_CARD, foreground=C_TEXT)
        st.configure("Sub.TLabel", background=C_CARD, foreground=C_SUB, font=("Microsoft YaHei UI", 8))
        st.configure("Head.TLabel", background=C_BG, foreground=C_TEXT,
                     font=("Microsoft YaHei UI", 11, "bold"))
        st.configure("TButton", padding=(10, 4))
        st.configure("Go.TButton", padding=(14, 8), font=("Microsoft YaHei UI", 10, "bold"))
        st.configure("TProgressbar", thickness=16)

    # ---------------- 布局 ----------------
    def _build(self):
        pad = {"padx": 14, "pady": (0, 8)}

        head = ttk.Frame(self)
        head.pack(fill="x", padx=14, pady=(12, 6))
        ttk.Label(head, text="中文字库烧写工具", style="Head.TLabel").pack(side="left")
        ttk.Label(head, text="HZK 点阵字库  →  STM32  →  W25Q64",
                  foreground=C_SUB, background=C_BG).pack(side="left", padx=(10, 0), pady=(2, 0))
        ttk.Button(head, text="帮助", width=5, command=self._help).pack(side="right")

        # 串口
        card1 = self._card()
        ttk.Label(card1, text="串口设置", style="Card.TLabel",
                  font=("Microsoft YaHei UI", 9, "bold")).grid(row=0, column=0, sticky="w")
        row = ttk.Frame(card1, style="Card.TFrame")
        row.grid(row=1, column=0, sticky="w", pady=(6, 0))

        ttk.Label(row, text="串口", style="Card.TLabel").pack(side="left")
        self.cbo_port = ttk.Combobox(row, textvariable=self.var_port, width=12, state="readonly")
        self.cbo_port.pack(side="left", padx=(4, 6))
        ttk.Button(row, text="刷新", width=6, command=self.refresh_ports).pack(side="left", padx=(0, 16))

        ttk.Label(row, text="波特率", style="Card.TLabel").pack(side="left")
        ttk.Combobox(row, textvariable=self.var_baud, values=BAUDS, width=9,
                     state="readonly").pack(side="left", padx=(4, 0))

        ttk.Label(card1, text="固件 UART_BAUD 默认 115200；改波特率需同步修改固件，否则收不到应答。",
                  style="Sub.TLabel").grid(row=2, column=0, sticky="w", pady=(6, 0))

        # 文件
        card2 = self._card()
        ttk.Label(card2, text="字库文件", style="Card.TLabel",
                  font=("Microsoft YaHei UI", 9, "bold")).grid(row=0, column=0, sticky="w")
        rowf = ttk.Frame(card2, style="Card.TFrame")
        rowf.grid(row=1, column=0, sticky="we", pady=(6, 0))
        rowf.columnconfigure(0, weight=1)
        ttk.Entry(rowf, textvariable=self.var_file).grid(row=0, column=0, sticky="we")
        ttk.Button(rowf, text="浏览…", width=8, command=self.pick_file).grid(row=0, column=1, padx=(6, 0))
        ttk.Label(card2, textvariable=self.var_info, style="Sub.TLabel").grid(
            row=2, column=0, sticky="w", pady=(6, 0))
        card2.columnconfigure(0, weight=1)

        # 操作 + 进度
        card3 = self._card()
        rowb = ttk.Frame(card3, style="Card.TFrame")
        rowb.grid(row=0, column=0, sticky="we")
        self.btn_start = ttk.Button(rowb, text="开始烧写", style="Go.TButton", command=self.start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(rowb, text="停止", command=self.stop, state="disabled")
        self.btn_stop.pack(side="left", padx=(8, 0))
        ttk.Label(rowb, textvariable=self.var_status, style="Sub.TLabel").pack(side="right")

        self.pb = ttk.Progressbar(card3, maximum=100, mode="determinate")
        self.pb.grid(row=1, column=0, sticky="we", pady=(10, 4))
        self.lbl_prog = ttk.Label(card3, text="进度  0%    0 / 0 字节    0.0 KB/s",
                                  style="Sub.TLabel")
        self.lbl_prog.grid(row=2, column=0, sticky="w")
        card3.columnconfigure(0, weight=1)

        # 日志
        card4 = self._card(fill="both", expand=True)
        ttk.Label(card4, text="日志", style="Card.TLabel",
                  font=("Microsoft YaHei UI", 9, "bold")).grid(row=0, column=0, sticky="w")
        wrap = ttk.Frame(card4, style="Card.TFrame")
        wrap.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)
        self.txt = tk.Text(wrap, height=10, wrap="word", relief="flat", bg="#0f172a",
                           fg="#d7dee8", insertbackground="#d7dee8",
                           font=("Consolas", 9), padx=8, pady=6)
        self.txt.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.txt.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.tag_configure("info", foreground="#d7dee8")
        self.txt.tag_configure("warn", foreground="#fbbf24")
        self.txt.tag_configure("err", foreground="#f87171")
        self.txt.tag_configure("ok", foreground="#4ade80")
        card4.columnconfigure(0, weight=1)
        card4.rowconfigure(1, weight=1)

        self.log("info", "就绪。选择串口和字库文件后点击“开始烧写”。")
        self.log("info", "接线：CH340 TX→PA10，RX→PA9，GND 共地；W25Q64 走 SPI1（CS=PA4）。")

    def _card(self, fill="x", expand=False):
        outer = tk.Frame(self, bg=C_CARD, highlightthickness=1,
                         highlightbackground="#e5e7eb")
        outer.pack(fill=fill, expand=expand, padx=14, pady=(0, 10))
        inner = tk.Frame(outer, bg=C_CARD, padx=12, pady=10)
        inner.pack(fill="both", expand=True)
        return inner

    # ---------------- 配置 ----------------
    def _load_cfg(self):
        cfg = {}
        try:
            with open(CONFIG, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
        except Exception:
            pass
        self.var_baud.set(cfg.get("baud", DEFAULT_BAUD))
        path = cfg.get("file") or DEFAULT_FILE
        if path and os.path.exists(path):
            self.var_file.set(path)
            self._update_info()

    def _save_cfg(self):
        try:
            with open(CONFIG, "w", encoding="utf-8") as fh:
                json.dump({"file": self.var_file.get(),
                           "baud": self.var_baud.get(),
                           "port": self.var_port.get()}, fh, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # ---------------- 交互 ----------------
    def refresh_ports(self):
        ports = list_ports()
        values = [p for p, _ in ports]
        self.cbo_port["values"] = values
        if values and self.var_port.get() not in values:
            prefer = next((p for p in values if p.upper() == "COM15"), values[0])
            self.var_port.set(prefer)
        if not values:
            self.var_status.set("未发现串口")

    def pick_file(self):
        path = filedialog.askopenfilename(
            title="选择字库文件",
            initialdir=self.var_file.get() and os.path.dirname(self.var_file.get()) or os.getcwd(),
            filetypes=[("字库文件", "HZK*"), ("所有文件", "*.*")])
        if path:
            self.var_file.set(path)
            self._update_info()

    def _update_info(self):
        path = self.var_file.get()
        if not path or not os.path.exists(path):
            self.var_info.set("尚未选择文件")
            return
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as fh:
                digest = crc32(fh.read())
            extra = f"{size // 24:,} 个 12×12 字模" if size % 24 == 0 else "大小非 24 的整数倍"
            self.var_info.set(f"{size:,} 字节     CRC32 0x{digest:08X}     {extra}")
        except Exception as exc:
            self.var_info.set(f"读取失败: {exc}")

    def _help(self):
        messagebox.showinfo(
            "使用说明",
            "1. 先给 STM32 烧好配套固件（工程 STM32-HZK12-UART-W25Q64，"
            "注意 Keil 里要加 STM32F10X_MD 宏，W25Q64 的 CS 接 PA4）。\n\n"
            "2. 接线：CH340 TX→PA10，RX→PA9，GND 必须共地；"
            "W25Q64 的 CS/CLK/DO/DI 接 PA4/PA5/PA6/PA7，3.3V 供电。\n\n"
            "3. 选串口、波特率（默认 115200）、字库文件，点“开始烧写”。\n\n"
            "4. 擦除约 2~5 秒，然后逐包传输；最后固件会回 CRC32 校验结果。\n\n"
            "支持任意大小的 HZK 点阵文件，固件按 24 字节/字（12×12）寻址显示。")

    # ---------------- 烧写 ----------------
    def start(self):
        if self.worker and self.worker.is_alive():
            return
        port = self.var_port.get().strip()
        path = self.var_file.get().strip()
        baud = int(self.var_baud.get() or DEFAULT_BAUD)

        if not port:
            messagebox.showwarning(APP_TITLE, "请先选择串口")
            return
        if not path or not os.path.exists(path):
            messagebox.showwarning(APP_TITLE, "请先选择字库文件")
            return

        self._save_cfg()
        for w in (self.btn_start,):
            w.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.pb["value"] = 0
        self.var_status.set("烧写中 …")
        self.t0 = time.monotonic()
        self.stop_evt.clear()
        self.log("info", "———————— 开始烧写 ————————")

        self.worker = threading.Thread(
            target=self._run, args=(port, path, baud), daemon=True)
        self.worker.start()

    def _run(self, port, path, baud):
        try:
            burn_worker(port, path, baud, self._emit, self.stop_evt)
        except BurnCancelled:
            self._emit("log", ("warn", "已停止"))
            self._emit("failed", "用户停止")
        except Exception as exc:
            self._emit("log", ("err", f"失败: {exc}"))
            self._emit("failed", str(exc))

    def stop(self):
        self.stop_evt.set()
        self.var_status.set("正在停止 …")

    def _emit(self, kind, payload):
        self.q.put((kind, payload))

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log(payload[0], payload[1])
                elif kind == "progress":
                    done, total, speed = payload
                    pct = done * 100.0 / total if total else 0
                    self.pb["value"] = pct
                    self.lbl_prog.configure(
                        text=f"进度 {pct:5.1f}%    {done:,} / {total:,} 字节    "
                             f"{speed:5.1f} KB/s    已用 {time.monotonic() - self.t0:5.1f}s")
                elif kind == "done":
                    self.pb["value"] = 100
                    self.var_status.set("完成")
                    self.log("ok", f"烧写完成，CRC32 0x{payload:08X}")
                    messagebox.showinfo(APP_TITLE,
                                        f"烧写成功！\n\nCRC32: 0x{payload:08X}\n\n"
                                        "复位板子后，OLED 应显示“请选择串口 / 正在发送”。")
                    self._finish()
                elif kind == "failed":
                    self.var_status.set("失败")
                    self.log("err", f"烧写失败: {payload}")
                    messagebox.showerror(APP_TITLE, f"烧写失败：\n{payload}")
                    self._finish()
        except queue.Empty:
            pass
        self.after(80, self._poll)

    def _finish(self):
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")

    def log(self, tag, msg):
        ts = time.strftime("%H:%M:%S")
        self.txt.configure(state="normal")
        self.txt.insert("end", f"[{ts}] {msg}\n", tag)
        self.txt.see("end")
        self.txt.configure(state="disabled")


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            messagebox.showerror(APP_TITLE, traceback.format_exc())
        except Exception:
            pass