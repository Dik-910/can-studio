"""五个功能页：连接、DID、故障码、刷写、报文监视。

界面只调用 canstudio 里已经有测试覆盖的接口，不在这里做任何协议编码。
"""
import os
import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QSpinBox,
    QDoubleSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from canstudio import dids
from canstudio import dtc as dtc_mod
from canstudio.flash import Cancelled, FlashJob, load_firmware
from canstudio.link import FrameMonitor
from canstudio.history import HistoryStore
from canstudio.signals import SignalDatabase, format_timestamp, parse_id_filter

from .trend import TrendChart


def describe_link(link):
    """链路的可读描述。

    不直接取 link.channel：链路接口只保证 send/recv，测试用的假链路没有
    通道名。按有无属性拼装，界面才不会因为换链路实现而崩。
    """
    parts = []
    channel = getattr(link, "channel", None)
    if channel:
        parts.append(str(channel))
    txid = getattr(link, "txid", None)
    rxid = getattr(link, "rxid", None)
    if txid is not None and rxid is not None:
        parts.append(f"0x{txid:03X} → 0x{rxid:03X}")
    return " ".join(parts) if parts else "已连接"


def make_table(headers, stretch_last=True):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.verticalHeader().setVisible(False)
    header = table.horizontalHeader()
    for i in range(len(headers) - 1):
        header.setSectionResizeMode(i, QHeaderView.ResizeToContents)
    if stretch_last:
        header.setSectionResizeMode(len(headers) - 1, QHeaderView.Stretch)
    return table


class Page(QWidget):
    """所有页的基类：拿到主窗口就能用它的后台任务与当前连接。"""

    title = "页面"

    def __init__(self, app):
        super().__init__()
        self.app = app

    def set_client(self, client):
        """连接建立或断开时调用。子类按需重写。"""

    def on_enter(self):
        """切换到本页时调用。"""


class ConnectionPage(Page):
    title = "连接"

    def __init__(self, app):
        super().__init__(app)

        self.iface = QLineEdit("vcan0")
        self.tx = QLineEdit("0x7E0")
        self.rx = QLineEdit("0x7E8")
        self.p2 = QSpinBox()
        self.p2.setRange(20, 5000)
        self.p2.setValue(50)
        self.p2.setSuffix(" ms")

        self.button = QPushButton("连接")
        self.button.clicked.connect(self.toggle)

        self.state = QLabel("未连接")
        self.state.setWordWrap(True)

        form = QGridLayout()
        form.addWidget(QLabel("接口"), 0, 0)
        form.addWidget(self.iface, 0, 1)
        form.addWidget(QLabel("请求 ID"), 1, 0)
        form.addWidget(self.tx, 1, 1)
        form.addWidget(QLabel("响应 ID"), 2, 0)
        form.addWidget(self.rx, 2, 1)
        form.addWidget(QLabel("P2"), 3, 0)
        form.addWidget(self.p2, 3, 1)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.button)
        layout.addWidget(self.state)
        layout.addStretch(1)

    def toggle(self):
        if self.app.client is not None:
            self.app.disconnect_client()
            return

        try:
            iface = self.iface.text().strip()
            tx = int(self.tx.text(), 0)
            rx = int(self.rx.text(), 0)
        except ValueError as exc:
            self.state.setText(f"参数不合法：{exc}")
            return

        self.button.setEnabled(False)
        self.state.setText("连接中…")

        def work():
            from canstudio.link import SocketCanLink
            from canstudio.uds import UdsClient

            link = SocketCanLink(channel=iface, txid=tx, rxid=rx)
            return UdsClient(link, p2_ms=self.p2.value())

        self.app.run(work, self.on_connected, self.on_failed)

    def on_connected(self, client):
        self.app.set_client(client)
        self.button.setText("断开")
        self.button.setEnabled(True)
        self.state.setText(f"已连接 {describe_link(client.link)}")
        self.app.log(f"已连接 {describe_link(client.link)}")

    def on_failed(self, message):
        self.button.setEnabled(True)
        self.state.setText(f"连接失败：{message}")
        self.app.log(f"连接失败：{message}")

    def set_client(self, client):
        if client is None:
            self.button.setText("连接")
            self.state.setText("未连接")


class SessionPage(Page):
    """会话、安全访问与保活。

    这三件事贯穿所有诊断操作：切换会话会把解锁状态清零，S3 超时回默认会话，
    长会话没有 3E 会被服务器踢出。单独一页的作用是让它们的状态始终可见，
    而不是写失败之后才回头猜原因。
    """

    title = "会话"

    SESSIONS = [("默认会话", 0x01), ("编程会话", 0x02), ("扩展会话", 0x03)]

    def __init__(self, app):
        super().__init__(app)

        self.unlocked = None
        self.ping_count = 0

        # ---- 会话 ----
        self.session_box = QComboBox()
        for name, code in self.SESSIONS:
            self.session_box.addItem(f"{name}（0x{code:02X}）", code)

        self.session_button = QPushButton("切换")
        self.session_button.clicked.connect(self.change)
        self.session_state = QLabel("未连接")

        session_row = QHBoxLayout()
        session_row.addWidget(QLabel("会话"))
        session_row.addWidget(self.session_box)
        session_row.addWidget(self.session_button)
        session_row.addWidget(self.session_state)
        session_row.addStretch(1)

        # ---- 安全访问 ----
        self.level = QSpinBox()
        self.level.setRange(1, 0x40)
        self.level.setValue(1)
        self.level.setMaximumWidth(70)

        self.unlock_button = QPushButton("取种子并解锁")
        self.unlock_button.clicked.connect(self.unlock)
        self.unlock_state = QLabel("未解锁")

        unlock_row = QHBoxLayout()
        unlock_row.addWidget(QLabel("安全等级"))
        unlock_row.addWidget(self.level)
        unlock_row.addWidget(self.unlock_button)
        unlock_row.addWidget(self.unlock_state)
        unlock_row.addStretch(1)

        # ---- 保活 ----
        self.keepalive = QCheckBox("保持会话（0x3E 00）")
        self.keepalive.toggled.connect(self.toggle_keepalive)
        self.ka_interval = QSpinBox()
        self.ka_interval.setRange(500, 10000)
        self.ka_interval.setSingleStep(500)
        self.ka_interval.setValue(2000)
        self.ka_interval.setSuffix(" ms")
        self.ka_interval.setMaximumWidth(100)
        self.ka_count = QLabel("")

        from PySide6.QtCore import QTimer
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.ping)

        ka_row = QHBoxLayout()
        ka_row.addWidget(self.keepalive)
        ka_row.addWidget(self.ka_interval)
        ka_row.addWidget(self.ka_count)
        ka_row.addStretch(1)

        hint = QLabel("切换会话会清零解锁状态；写 DID 前若已超时，需重新解锁。"
                      "长会话没有保活会在 S3 超时后回默认会话。")
        hint.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addLayout(session_row)
        layout.addLayout(unlock_row)
        layout.addLayout(ka_row)
        layout.addWidget(hint)
        layout.addStretch(1)

    # ---------------- 会话 ----------------

    def change(self):
        client = self.app.require_client()
        if client is None:
            return

        code = self.session_box.currentData()
        self.session_state.setText("切换中…")

        def work():
            client.change_session(code)
            return code

        self.app.run(work, self.on_session, self.on_error)

    def on_session(self, code):
        # 切会话清零安全访问状态，这是服务器行为，界面必须跟着变
        self.unlocked = None
        self.unlock_state.setText("未解锁")

        name = dict((c, n) for n, c in self.SESSIONS).get(code, f"0x{code:02X}")
        self.session_state.setText(f"{name}（0x{code:02X}）")
        self.app.log(f"会话切换：{name}")

    # ---------------- 安全访问 ----------------

    def unlock(self):
        client = self.app.require_client()
        if client is None:
            return

        level = self.level.value()
        self.unlock_state.setText("解锁中…")

        def work():
            client.unlock(level)
            return level

        self.app.run(work, self.on_unlocked, self.on_error)

    def on_unlocked(self, level):
        self.unlocked = level
        self.unlock_state.setText(f"已解锁（等级 {level}）")
        self.app.log(f"安全访问通过：等级 {level}")

    def on_error(self, message):
        self.unlock_state.setText("失败")
        self.app.log(f"会话操作失败：{message}")

    # ---------------- 保活 ----------------

    def toggle_keepalive(self, enabled):
        if not enabled:
            self.timer.stop()
            return

        if self.app.client is None:
            self.keepalive.setChecked(False)
            self.app.log("先连接再开保持会话")
            return

        self.timer.start(self.ka_interval.value())
        self.app.log(f"保持会话已开启，{self.ka_interval.value() / 1000:.1f} s 一次")

    def stop_keepalive(self):
        if self.timer.isActive():
            self.timer.stop()
        if self.keepalive.isChecked():
            self.keepalive.blockSignals(True)
            self.keepalive.setChecked(False)
            self.keepalive.blockSignals(False)

    def ping(self):
        client = self.app.client
        if client is None:
            self.stop_keepalive()
            return
        # 上一拍还没回来就跳过，不往总线上堆请求
        if self.app.runner.busy():
            return

        self.app.run(client.tester_present, self.on_ping, self.on_error)

    def on_ping(self, _result):
        self.ping_count += 1
        self.ka_count.setText(f"已发 {self.ping_count} 次")

    def set_client(self, client):
        if client is None:
            self.stop_keepalive()
            self.session_state.setText("未连接")
            self.unlocked = None
            self.unlock_state.setText("未解锁")


class DidPage(Page):
    """DID 读写与周期读取。

    表来自 app.did_table，可以随时换成别的 ECU 的配置 —— 换 ECU 不该改源码。
    """

    title = "数据标识"

    def __init__(self, app):
        super().__init__(app)
        self.specs = []

        self.table = make_table(["名称", "DID", "值", "耗时", "属性"])
        self.table.setColumnWidth(3, 70)
        self.table.setColumnWidth(4, 60)

        self.table_path = QLineEdit()
        self.table_path.setReadOnly(True)
        load_table = QPushButton("载入表")
        load_table.clicked.connect(self.browse_table)

        self.read_all = QPushButton("全部读取")
        self.read_all.clicked.connect(lambda: self.read(self.specs))
        self.read_one = QPushButton("读取选中")
        self.read_one.clicked.connect(self.read_selected)
        self.write_one = QPushButton("写入选中")
        self.write_one.clicked.connect(self.write_selected)
        self.export = QPushButton("导出 CSV")
        self.export.clicked.connect(self.export_csv)
        self.value_edit = QLineEdit()
        self.value_edit.setPlaceholderText("十六进制字节，如 3C")

        self.poll = QCheckBox("周期读取")
        self.poll.toggled.connect(self.toggle_polling)
        self.interval = QDoubleSpinBox()
        self.interval.setRange(0.2, 30.0)
        self.interval.setSingleStep(0.5)
        self.interval.setValue(1.0)
        self.interval.setSuffix(" s")
        self.interval.setMaximumWidth(90)

        from PySide6.QtCore import QTimer
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll_once)

        top = QHBoxLayout()
        top.addWidget(QLabel("DID 表"))
        top.addWidget(self.table_path)
        top.addWidget(load_table)

        buttons = QHBoxLayout()
        buttons.addWidget(self.read_all)
        buttons.addWidget(self.read_one)
        buttons.addWidget(self.value_edit)
        buttons.addWidget(self.write_one)
        buttons.addWidget(self.export)
        buttons.addStretch(1)
        buttons.addWidget(self.poll)
        buttons.addWidget(self.interval)

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addLayout(buttons)
        layout.addWidget(self.table)

        self.rebuild()

    # ---------------- 表 ----------------

    def rebuild(self):
        table = self.app.did_table
        self.specs = list(table)
        self.table_path.setText(table.path or f"内置表（{table.name}）")
        self.table.setRowCount(len(self.specs))

        for row, spec in enumerate(self.specs):
            self.table.setItem(row, 0, QTableWidgetItem(spec.name))
            self.table.setItem(row, 1, QTableWidgetItem(f"0x{spec.did:04X}"))
            self.table.setItem(row, 2, QTableWidgetItem("—"))
            self.table.setItem(row, 3, QTableWidgetItem("—"))
            marker = QTableWidgetItem("可写" if spec.writable else "")
            self.table.setItem(row, 4, marker)

    def browse_table(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 DID 表", "config",
                                              "JSON (*.json)")
        if path:
            self.apply_table(path)

    def apply_table(self, path):
        """切换到另一张 DID 表。载入失败时保留原表，不让界面变空。"""
        from canstudio.dids import DidTable

        try:
            table = DidTable.load(path)
        except Exception as exc:
            self.app.log(f"DID 表载入失败：{exc}")
            return False

        self.app.did_table = table
        self.stop_polling()
        self.rebuild()
        self.app.log(f"DID 表已切换：{len(table)} 项（{path}）")
        return True

    # ---------------- 读取 ----------------

    def read_selected(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        self.read([self.specs[r] for r in rows])

    def read(self, specs):
        if not specs:
            return

        client = self.app.require_client()
        if client is None:
            return

        # 一次后台任务读完所有 DID：每个 DID 单开线程会瞬间堆出几十个线程
        def work():
            results = []
            for spec in specs:
                started = time.monotonic()
                try:
                    raw = client.read_did(spec.did)
                    cost = (time.monotonic() - started) * 1000.0
                    results.append((spec.did, raw, None, cost))
                except Exception as exc:
                    cost = (time.monotonic() - started) * 1000.0
                    results.append((spec.did, None, str(exc), cost))
            return results

        self.app.run(work, self.on_values, self.on_error)

    def on_values(self, results):
        changed = []
        for did, raw, error, cost in results:
            row = next((i for i, spec in enumerate(self.specs) if spec.did == did), None)
            if row is None:
                continue

            # 耗时单列出来：同一条总线上 3 ms 和 300 ms 是两种问题
            self.table.setItem(row, 3, QTableWidgetItem(f"{cost:.0f} ms"))

            if error is not None:
                self.table.setItem(row, 2, QTableWidgetItem(f"<{error}>"))
                continue

            label, value = self.app.did_table.describe(did, raw)
            previous = self.table.item(row, 2).text()
            self.table.setItem(row, 2, QTableWidgetItem(value))
            if previous not in ("—", value):
                changed.append(f"{label}={value}")
        if changed:
            self.app.log("变化：" + "  ".join(changed))

    def export_csv(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出 DID 表", "dids.csv",
                                              "CSV (*.csv)")
        if path:
            self.export_rows(path)

    def export_rows(self, path):
        """把当前表格写成 CSV。用例直接调这个，绕开文件对话框。"""
        import csv

        with open(path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["名称", "DID", "值", "耗时", "属性"])
            for row in range(self.table.rowCount()):
                writer.writerow([
                    self.table.item(row, col).text() if self.table.item(row, col) else ""
                    for col in range(self.table.columnCount())
                ])

        self.app.log(f"已导出 {self.table.rowCount()} 行到 {path}")
        return path

    def on_error(self, message):
        self.app.log(f"读取失败：{message}")

    # ---------------- 写入 ----------------

    def write_selected(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        if len(rows) != 1:
            self.app.log("写入前请选中一行")
            return

        spec = self.specs[rows[0]]
        if not spec.writable:
            self.app.log(f"{spec.name} 不可写")
            return

        try:
            data = bytes.fromhex(self.value_edit.text().replace(" ", ""))
        except ValueError:
            self.app.log("写入值必须是十六进制字节")
            return

        if spec.length is not None and len(data) != spec.length:
            self.app.log(f"{spec.name} 需要 {spec.length} 字节，给了 {len(data)} 字节")
            return

        client = self.app.require_client()
        if client is None:
            return

        def work():
            started = time.monotonic()
            client.change_session(spec.session if spec.session > 0x01 else 0x03)
            client.unlock(1)
            client.write_did(spec.did, data)
            raw = client.read_did(spec.did)
            return (spec.did, raw, None, (time.monotonic() - started) * 1000.0)

        self.app.run(work, lambda result: self.on_values([result]), self.on_error)

    # ---------------- 周期读取 ----------------

    def toggle_polling(self, enabled):
        if enabled:
            if self.app.client is None:
                self.poll.setChecked(False)
                self.app.log("先连接再开周期读取")
                return
            self.timer.start(int(self.interval.value() * 1000))
            self.app.log(f"周期读取已开启，{self.interval.value():.1f} s")
        else:
            self.stop_polling()

    def stop_polling(self):
        if self.timer.isActive():
            self.timer.stop()
        if self.poll.isChecked():
            self.poll.blockSignals(True)
            self.poll.setChecked(False)
            self.poll.blockSignals(False)
            self.app.log("周期读取已停止")

    def poll_once(self):
        # 上一轮还没跑完就跳过这一拍，否则请求会在总线上堆积
        if self.app.runner.busy() or self.app.client is None:
            return
        self.read(self.specs)

    def on_enter(self):
        pass

    def set_client(self, client):
        if client is None:
            self.stop_polling()


def status_bits(status):
    """状态字节 -> 置位的位名，按 ISO 14229-1 的位序拼接。

    比一行中文描述更适合排成列：哪几位同时成立一眼能数出来。
    """
    return " ".join(name for bit, name, _ in dtc_mod.STATUS_BITS if status & bit)


def extended_summary(extended):
    """扩展数据记录摘要。

    记录 0x01 是 10 字节厂商格式：发生次数 + 老化进度 + 首次/最近发生时刻
    （小端毫秒）。长度对不上就原样给十六进制，不按 10 字节硬解 ——
    换 ECU 之后记录长度会变，猜错比不猜更糟。
    """
    if not extended:
        return "—"
    if len(extended) < 10:
        return extended.hex(" ").upper()

    occurrence = extended[0]
    aging = extended[1]
    first = int.from_bytes(extended[2:6], "little")
    last = int.from_bytes(extended[6:10], "little")
    return f"{occurrence} 次 · 老化 {aging} 循环 · 最近 {last} ms"


def snapshot_summary(snapshot, limit=2):
    """快照摘要：只列前几项，完整内容进日志。"""
    if not snapshot:
        return "—"

    parts = []
    for did, raw in snapshot[:limit]:
        label, value = dids.describe(did, raw)
        parts.append(f"{label}={value}")

    more = "" if len(snapshot) <= limit else f" …共 {len(snapshot)} 项"
    return "，".join(parts) + more


class DtcPage(Page):
    """故障码：读码、状态位、扩展数据与快照、清码。

    列的结构对齐诊断工具的故障记忆窗口：一条 DTC 一行，状态位单独成列；
    扩展数据回答「发生过几次、老化到哪」，快照回答「当时工况是什么」。
    """

    title = "故障码"

    HEADERS = ["DTC", "状态", "状态位", "出现 / 老化", "快照"]

    def __init__(self, app):
        super().__init__(app)

        self.table = make_table(self.HEADERS)
        self.table.setColumnWidth(3, 150)
        self.table.setColumnWidth(4, 240)
        self.entries = []

        self.mask = QLineEdit("0xFF")
        self.mask.setMaximumWidth(80)
        self.mask.setToolTip("状态可用掩码（0x19 02 的第三字节），0xFF 表示不过滤")

        self.read_button = QPushButton("读取")
        self.read_button.clicked.connect(self.read)
        self.detail_button = QPushButton("读详情")
        self.detail_button.setToolTip("0x19 06 读扩展数据，0x19 04 读快照；未选中行则对该页全部 DTC")
        self.detail_button.clicked.connect(self.detail)
        self.clear_button = QPushButton("清除")
        self.clear_button.clicked.connect(self.clear)
        self.support_button = QPushButton("支持列表")
        self.support_button.setToolTip("0x19 01 读可用掩码与条数，0x19 0A 列出全部支持的码")
        self.support_button.clicked.connect(self.supported)
        self.avail_label = QLabel("可用掩码 —")

        # 清码不可逆，默认弹确认框；用例把它替换成直接返回 True 的函数
        self.confirm = self._ask_confirm

        buttons = QHBoxLayout()
        buttons.addWidget(QLabel("状态掩码"))
        buttons.addWidget(self.mask)
        buttons.addWidget(self.read_button)
        buttons.addWidget(self.support_button)
        buttons.addWidget(self.detail_button)
        buttons.addWidget(self.clear_button)
        buttons.addWidget(self.avail_label)
        buttons.addStretch(1)

        layout = QVBoxLayout(self)
        layout.addLayout(buttons)
        layout.addWidget(self.table)

    def _ask_confirm(self, text):
        from PySide6.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            self, "确认", text,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return answer == QMessageBox.Yes

    def read(self):
        client = self.app.require_client()
        if client is None:
            return

        mask = int(self.mask.text(), 0)

        def work():
            payload = client.read_dtc(0x02, mask=mask)
            return dtc_mod.parse_report_by_mask(payload)

        self.app.run(work, self.on_entries, self.on_error)

    def on_entries(self, entries):
        self.entries = list(entries)
        self.table.setRowCount(len(self.entries))

        for row, entry in enumerate(self.entries):
            self.table.setItem(row, 0, QTableWidgetItem(entry.text))
            self.table.setItem(row, 1, QTableWidgetItem(f"0x{entry.status:02X}"))
            self.table.setItem(row, 2, QTableWidgetItem(status_bits(entry.status)))
            self.table.setItem(row, 3, QTableWidgetItem("—"))
            self.table.setItem(row, 4, QTableWidgetItem("—"))

        self.app.log(f"读到 {len(entries)} 条故障")

    def supported(self):
        """列 ECU 支持的全部故障码，并取出可用掩码。

        与「读取」的区别：0x19 02 只回当前置位的，0x19 0A 回「支持哪些」。
        一台健康的 ECU 前者为空、后者非空 —— 分不清这两件事，就会把
        「没有故障」误读成「不支持故障码」。
        """
        client = self.app.require_client()
        if client is None:
            return

        def work():
            info = dtc_mod.parse_report_number(client.read_dtc(0x01))
            entries = dtc_mod.parse_report_by_mask(client.read_dtc(0x0A))
            return info, entries

        self.app.run(work, self.on_supported, self.on_error)

    def on_supported(self, payload):
        info, entries = payload
        self.avail_label.setText(
            f"可用掩码 0x{info['availability']:02X} · 格式 0x{info['format']:02X}"
            f" · 支持 {len(entries)} 条")
        self.on_entries(entries)
        self.app.log(f"支持 {len(entries)} 条故障码，可用掩码 0x{info['availability']:02X}")

    def clear(self):
        client = self.app.require_client()
        if client is None:
            return

        if not self.confirm("将清除全部故障码，且不可撤销。"):
            self.app.log("已取消清除")
            return

        def work():
            client.change_session(0x03)
            client.clear_dtc(0xFFFFFF)

        self.app.run(work, lambda _: self.read(), self.on_error)

    def detail(self):
        """读选中行（未选中则全部）的扩展数据与快照。"""
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        targets = [self.entries[r] for r in rows] if rows else list(self.entries)

        if not targets:
            self.app.log("先读取故障码")
            return

        client = self.app.require_client()
        if client is None:
            return

        lengths = dids.did_lengths()

        def work():
            out = []
            for entry in targets:
                item = {"code": entry.code, "ext": None, "snapshot": None,
                        "errors": []}
                # 两条记录分开取：一条失败不该把另一条也丢掉
                try:
                    payload = client.read_dtc(0x06, dtc=entry.code, record=0x01)
                    item["ext"] = dtc_mod.parse_extended_data(payload)
                except Exception as exc:
                    item["errors"].append(f"扩展数据：{exc}")

                try:
                    # 0x19 04 要带快照记录号（19 04 + DTC3 + record），少一个字节
                    # 服务器回 NRC 0x13，不是「没有快照」
                    payload = client.read_dtc(0x04, dtc=entry.code, record=0x01)
                    item["snapshot"] = dtc_mod.parse_snapshot_by_dtc(payload, lengths)
                except Exception as exc:
                    item["errors"].append(f"快照：{exc}")

                out.append(item)
            return out

        self.app.run(work, self.on_details, self.on_error)

    def on_details(self, items):
        for item in items:
            row = next((i for i, e in enumerate(self.entries) if e.code == item["code"]),
                       None)
            if row is None:
                continue

            entry = self.entries[row]
            ext = item["ext"]
            snap = item["snapshot"]

            if ext is not None:
                self.table.setItem(row, 3,
                                   QTableWidgetItem(extended_summary(ext.extended)))
            if snap is not None:
                self.table.setItem(row, 4,
                                   QTableWidgetItem(snapshot_summary(snap.snapshot)))

            self.app.log(f"{entry.text} 状态 0x{entry.status:02X} {status_bits(entry.status)}")
            if ext is not None:
                self.app.log(f"    扩展：{extended_summary(ext.extended)}")
            if snap is not None:
                for did, raw in snap.snapshot:
                    label, value = dids.describe(did, raw)
                    self.app.log(f"    0x{did:04X} {label} = {value}")
            for message in item["errors"]:
                self.app.log(f"    {message}")

        self.app.log(f"详情 {len(items)} 条")

    def on_error(self, message):
        self.app.log(f"故障码操作失败：{message}")


class FlashPage(Page):
    title = "刷写"

    def __init__(self, app):
        super().__init__(app)

        self.path = QLineEdit()
        self.path.setPlaceholderText("选择 .hex / .s19 / .bin")
        browse = QPushButton("浏览…")
        browse.clicked.connect(self.browse)

        self.base = QLineEdit("0x08000000")
        self.base.setMaximumWidth(120)
        self.base_label = QLabel("基地址")

        self.verify = QCheckBox("刷完校验 CRC")
        self.verify.setChecked(True)

        # 摘要 DID 是第二道独立确认：不依赖 0x31 例程，直接从 ECU 读回
        # (CRC32, 长度) 与本地固件比对。ECU 不回这个 DID 时只记一条日志。
        self.reset_on_fail = QCheckBox("失败后复位 ECU（11 01）")
        self.reset_on_fail.setChecked(True)
        self.reset_on_fail.setToolTip("刷写中途失败时 ECU 可能停在编程会话，"
                                      "复位一次才能回到默认会话重新开始")

        self.digest_check = QCheckBox("刷后比对摘要")
        self.digest_check.setChecked(True)
        self.digest_did = QLineEdit("0x0301")
        self.digest_did.setMaximumWidth(90)

        self.start = QPushButton("开始刷写")
        self.start.clicked.connect(self.run_flash)
        self.cancel = QPushButton("取消")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self.cancel_flash)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("%p%  (%v / %m 字节)")

        row = QHBoxLayout()
        row.addWidget(self.path)
        row.addWidget(browse)
        row.addWidget(self.base_label)
        row.addWidget(self.base)

        buttons = QHBoxLayout()
        buttons.addWidget(self.verify)
        buttons.addWidget(self.digest_check)
        buttons.addWidget(self.reset_on_fail)
        buttons.addWidget(self.digest_did)
        buttons.addStretch(1)
        buttons.addWidget(self.start)
        buttons.addWidget(self.cancel)

        layout = QVBoxLayout(self)
        layout.addLayout(row)
        layout.addLayout(buttons)
        layout.addWidget(self.progress)
        layout.addStretch(1)

        self._cancel_flag = False
        self._last = None

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择固件", "", "固件 (*.hex *.s19 *.srec *.mot *.bin);;所有文件 (*)")
        if path:
            self.path.setText(path)

    def run_flash(self):
        client = self.app.require_client()
        if client is None:
            return

        try:
            image = load_firmware(self.path.text(), base_address=int(self.base.text(), 0))
        except Exception as exc:
            self.app.log(f"读取固件失败：{exc}")
            return

        self.app.log(f"固件 {image.size} 字节，起始 0x{image.start:08X}，"
                     f"crc32 0x{image.crc32:08X}")

        self._cancel_flag = False
        self.start.setEnabled(False)
        self.cancel.setEnabled(True)
        self.progress.setRange(0, image.size)
        self.progress.setValue(0)

        job = FlashJob(client, verify_routine=0x0202 if self.verify.isChecked() else None)

        def work():
            return job.run(image,
                           progress=self.on_progress,
                           cancel=lambda: self._cancel_flag)

        self.app.run(work, self.on_done, self.on_failed)

    def on_progress(self, sent, total):
        # 这个回调在后台线程里，只能通过信号回界面；这里直接改控件在
        # 单核抢占下偶发花屏，所以走 app.post。见 MainWindow.post。
        self.app.post(lambda: self.progress.setValue(sent))

    def on_done(self, result):
        self.start.setEnabled(True)
        self.cancel.setEnabled(False)
        self.progress.setValue(self.progress.maximum())
        text = f"完成：{result.bytes_written} 字节 / {result.blocks} 块，{result.elapsed_s:.2f} s"
        if result.crc_ecu is not None:
            text += f"，CRC 0x{result.crc_ecu:08X} 校验通过"
        self.app.log(text)

        self._last = result
        if self.digest_check.isChecked():
            self.read_digest(result)

    def read_digest(self, result):
        """刷完从 ECU 读回 (CRC32, 长度)，与本地固件比对。

        与 0x31 0202 的差别：那个是让 ECU 自己算，这个是 ECU 报它存着的是什么。
        两条都过，才说明「写进去的」就是「发出去的」。
        """
        client = self.app.client
        if client is None:
            return

        try:
            did = int(self.digest_did.text(), 0)
        except ValueError:
            self.app.log("摘要 DID 必须是数值，例如 0x0301")
            return

        def work():
            raw = client.read_did(did)
            if len(raw) < 8:
                raise ValueError(f"DID 0x{did:04X} 返回 {len(raw)} 字节，期望 8")
            return (int.from_bytes(raw[0:4], "big"), int.from_bytes(raw[4:8], "big"))

        self.app.run(work, lambda pair: self.on_digest(result, pair),
                     lambda message: self.app.log(f"摘要读取失败：{message}"))

    def on_digest(self, result, pair):
        crc_ecu, size_ecu = pair
        same = (crc_ecu == result.crc_local and size_ecu == result.bytes_written)

        if same:
            self.app.log(f"摘要一致：CRC32 0x{crc_ecu:08X} / {size_ecu} 字节")
        else:
            self.app.log(
                f"摘要不一致：ECU 0x{crc_ecu:08X} / {size_ecu} 字节，"
                f"本地 0x{result.crc_local:08X} / {result.bytes_written} 字节")

    def on_failed(self, message):
        self.start.setEnabled(True)
        self.cancel.setEnabled(False)
        self.progress.setValue(0)
        self.app.log(f"刷写失败：{message}")

        if self.reset_on_fail.isChecked():
            self.reset_ecu()

    def reset_ecu(self):
        """失败后复位一次。

        刷写中途失败时 ECU 常常停在编程会话或半擦除状态，留在那里连
        「重新开始」都发不出去。复位不修复任何东西，它只是把状态清干净。
        """
        client = self.app.client
        if client is None:
            self.app.log("无连接，跳过复位")
            return

        self.app.run(lambda: client.ecu_reset(0x01),
                     lambda _r: self.app.log("已发送复位（11 01）"),
                     lambda m: self.app.log(f"复位失败：{m}"))

    def cancel_flash(self):
        self._cancel_flag = True
        self.app.log("已请求取消，将在当前块结束后停止")


class MonitorPage(Page):
    """原始帧监视 + 按 DBC 解析。

    用的是独立开的原始帧套接字（FrameMonitor），不是 UDS 那条链路：
    后者看到的是 ISO-TP 重组后的报文，看不到总线上真正流动的周期帧。
    """

    title = "报文监视"
    frame_seen = Signal(object)

    DEFAULT_DBC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "..", "can-node", "docs", "can_matrix.dbc")

    def __init__(self, app, monitor_factory=None):
        super().__init__(app)
        self._monitor_factory = monitor_factory or self._open_monitor
        self._stop = False
        self.db = None
        self.filter_ids = set()
        self.filtered_out = 0
        self.held = 0
        self.counts = {}
        self._uplink = None
        self._monitor = None
        self.tx_sent = 0
        self.frame_seen.connect(self.append_row)

        self.table = make_table(["时刻", "ID", "报文", "字节", "解析"])

        self.dbc_path = QLineEdit()
        if os.path.exists(self.DEFAULT_DBC):
            self.dbc_path.setText(os.path.normpath(self.DEFAULT_DBC))
        load_dbc = QPushButton("载入 DBC")
        load_dbc.clicked.connect(self.load_dbc)
        browse = QPushButton("…")
        browse.setMaximumWidth(30)
        browse.clicked.connect(self.browse_dbc)

        self.toggle = QPushButton("开始")
        self.toggle.clicked.connect(self.toggle_capture)
        clear = QPushButton("清空")
        clear.clicked.connect(self.clear_rows)
        export = QPushButton("导出")
        export.setToolTip("把当前表格写成 CSV，用于留证或比对")
        export.clicked.connect(self.export_csv)
        self.keepalive = QCheckBox("保持会话（0x3E）")
        self.keepalive.setChecked(True)

        top = QHBoxLayout()
        top.addWidget(QLabel("DBC"))
        top.addWidget(self.dbc_path)
        top.addWidget(browse)
        top.addWidget(load_dbc)

        # 数据源：直连总线，或读网关的 MQTT 上行。
        # 站在网关后面时总线上的周期帧看不到，只能走 MQTT
        self.source = QComboBox()
        self.source.addItem("CAN 接口", "can")
        self.source.addItem("网关 MQTT", "mqtt")
        self.broker = QLineEdit("127.0.0.1:1883")
        self.broker.setMaximumWidth(160)
        self.topic_edit = QLineEdit("gw/can")
        self.topic_edit.setMaximumWidth(120)

        # 监视接口可以独立于 UDS 连接：诊断链在 vcan0，节点周期帧在 vcan1，
        # 两个总线上看到的东西不一样，绑死在连接上就只能看到一个。
        self.iface_edit = QLineEdit()
        self.iface_edit.setMaximumWidth(140)
        self.iface_edit.setPlaceholderText("留空跟随连接")

        src_row = QHBoxLayout()
        src_row.addWidget(QLabel("数据源"))
        src_row.addWidget(self.source)
        src_row.addWidget(QLabel("接口"))
        src_row.addWidget(self.iface_edit)
        src_row.addWidget(QLabel("broker"))
        src_row.addWidget(self.broker)
        src_row.addWidget(QLabel("主题"))
        src_row.addWidget(self.topic_edit)
        src_row.addStretch(1)

        # 过滤与暂停：0x181 每 20ms 一帧，不筛会把 0x180 淹掉
        self.id_filter = QLineEdit()
        self.id_filter.setPlaceholderText("只看这些 ID，如 0x180 0x181；留空显示全部")
        self.id_filter.textChanged.connect(self.update_filter)

        # 发送：只对 CAN 接口数据源有效。MQTT 是上行，不能往回发。
        self.tx_id = QLineEdit("0x7E0")
        self.tx_id.setMaximumWidth(90)
        self.tx_data = QLineEdit()
        self.tx_data.setPlaceholderText("十六进制字节，如 02 10 03")
        self.send_button = QPushButton("发送")
        self.send_button.clicked.connect(self.send_frame)
        self.tx_count = QLabel("")

        send_row = QHBoxLayout()
        send_row.addWidget(QLabel("发送 ID"))
        send_row.addWidget(self.tx_id)
        send_row.addWidget(QLabel("数据"))
        send_row.addWidget(self.tx_data)
        send_row.addWidget(self.send_button)
        send_row.addWidget(self.tx_count)
        send_row.addStretch(1)

        self.pause = QPushButton("暂停")
        self.pause.setCheckable(True)
        self.pause.setToolTip("暂停后不再插入新行，采集继续")
        self.pause.toggled.connect(self.toggle_pause)

        self.pause_hint = QLabel("")
        self.count_label = QLabel("")
        self.count_label.setStyleSheet("color: gray")

        buttons = QHBoxLayout()
        buttons.addWidget(self.toggle)
        buttons.addWidget(clear)
        buttons.addWidget(export)
        buttons.addWidget(self.keepalive)
        buttons.addWidget(QLabel("  过滤"))
        buttons.addWidget(self.id_filter)
        buttons.addWidget(self.pause)
        buttons.addWidget(self.pause_hint)
        buttons.addStretch(1)
        buttons.addWidget(self.count_label)

        # 曲线：表格看「有没有动」，曲线看「往哪动」
        self.chart = TrendChart(window_s=10.0)
        self.signal_combo = QComboBox()
        self.signal_combo.setMinimumWidth(220)
        self.signal_combo.setToolTip("从 DBC 里选一个信号加进曲线")
        # 右轴给量纲差得远的信号。不做自动判断：读数时必须知道某条线看哪根轴
        self.axis_box = QComboBox()
        self.axis_box.addItem("左轴", 0)
        self.axis_box.addItem("右轴", 1)
        self.axis_box.setToolTip("加入时决定这条曲线读哪根纵轴；已在图中的信号先移除再加入")
        self.chart_button = QPushButton("加入/移除曲线")
        self.chart_button.clicked.connect(self.toggle_chart_series)
        clear_chart = QPushButton("清空曲线")
        clear_chart.clicked.connect(self.chart.clear)

        chart_row = QHBoxLayout()
        chart_row.addWidget(QLabel("曲线"))
        chart_row.addWidget(self.signal_combo)
        chart_row.addWidget(self.axis_box)
        chart_row.addWidget(self.chart_button)
        chart_row.addWidget(clear_chart)
        chart_row.addStretch(1)

        body = QSplitter(Qt.Vertical)
        body.addWidget(self.table)
        chart_box = QWidget()
        chart_layout = QVBoxLayout(chart_box)
        chart_layout.setContentsMargins(0, 4, 0, 0)
        chart_layout.addLayout(chart_row)
        chart_layout.addWidget(self.chart)
        body.addWidget(chart_box)
        body.setSizes([380, 220])

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addLayout(src_row)
        layout.addLayout(buttons)
        layout.addLayout(send_row)
        layout.addWidget(body)

        if self.dbc_path.text():
            self.load_dbc(quiet=True)

    # ---------------- DBC ----------------

    def browse_dbc(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 DBC", "", "DBC (*.dbc)")
        if path:
            self.dbc_path.setText(path)
            self.load_dbc()

    def load_dbc(self, quiet=False):
        path = self.dbc_path.text().strip()
        if not path:
            return

        try:
            self.db = SignalDatabase.load(path)
        except Exception as exc:
            self.db = None
            self.app.log(f"DBC 载入失败：{exc}")
            return

        self.refill_signal_combo()
        names = ", ".join(msg.name for msg in self.db.messages[:4])
        if not quiet:
            self.app.log(f"DBC 已载入：{len(self.db)} 条报文（{names}…）")
        self.app.status.showMessage(f"DBC: {os.path.basename(path)}", 4000)

    def refill_signal_combo(self):
        self.signal_combo.clear()
        if self.db is None:
            return

        for msg in self.db.messages:
            for signal in msg.signals:
                self.signal_combo.addItem(
                    f"0x{msg.frame_id:03X} {msg.name}.{signal.name}",
                    (msg.frame_id, signal.name))

    @staticmethod
    def series_key(frame_id, signal_name):
        return f"{frame_id:03X}.{signal_name}"

    def add_series_for(self, frame_id, signal_name, axis=0):
        """直接按 ID 与信号名加曲线，测试与脚本用。"""
        key = self.series_key(frame_id, signal_name)
        if self.chart.series(key) is None:
            self.chart.add_series(key, f"0x{frame_id:03X}.{signal_name}", axis=axis)
        return key

    def toggle_chart_series(self):
        data = self.signal_combo.currentData()
        if not data or self.db is None:
            return

        frame_id, signal_name = data
        key = self.series_key(frame_id, signal_name)
        label = self.signal_combo.currentText().split(" ", 1)[-1]

        if self.chart.series(key) is not None:
            self.chart.remove_series(key)
            self.app.log(f"曲线移除 {label}")
        else:
            axis = self.axis_box.currentData()
            self.chart.add_series(key, label, axis=axis)
            self.app.log(f"曲线加入 {label}（{'右轴' if axis else '左轴'}）")

    # ---------------- 采集 ----------------

    def _open_monitor(self, channel):
        return FrameMonitor(channel)

    def toggle_capture(self):
        if self.toggle.text() == "停止":
            self._stop = True
            self.stop_source()
            self.toggle.setText("开始")
            return

        if self.source.currentData() == "mqtt":
            self.start_mqtt()
            return

        client = self.app.client
        typed = self.iface_edit.text().strip()
        channel = typed or (getattr(client.link, "channel", None) if client else None)

        if client is None and not typed:
            self.app.log("先连接，或在「接口」里填总线名")
            return
        if not channel and self._monitor_factory is self._open_monitor:
            self.app.log("当前链路没有通道名，在「接口」里填总线名")
            return

        try:
            monitor = self._monitor_factory(channel)
        except Exception as exc:
            self.app.log(f"打开监视失败：{exc}")
            return

        self._monitor = monitor
        self.app.log(f"监视 {channel}（原始帧）")
        self._stop = False
        self.toggle.setText("停止")

        def work():
            last_ping = 0.0
            try:
                while not self._stop:
                    now = time.monotonic()
                    if (self.keepalive.isChecked() and client is not None
                            and now - last_ping > 2.0):
                        try:
                            client.tester_present()
                        except Exception:
                            pass
                        last_ping = now
                    item = monitor.read(0.1)
                    if item is not None:
                        self.frame_seen.emit(item)
            finally:
                monitor.close()
                self._monitor = None
            return None

        self.app.run(work, lambda _: None, lambda m: self.app.log(f"监视中止：{m}"))

    def clear_rows(self):
        self.table.setRowCount(0)
        self.reset_counters()

    def export_csv(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出报文", "frames.csv",
                                              "CSV (*.csv)")
        if path:
            self.export_rows(path)

    def export_rows(self, path):
        """把当前表格写成 CSV。表里只有最近 200 行，导出的是「看得见的那一段」。"""
        import csv

        headers = [self.table.horizontalHeaderItem(c).text()
                   for c in range(self.table.columnCount())]

        with open(path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            for row in range(self.table.rowCount()):
                writer.writerow([
                    self.table.item(row, col).text() if self.table.item(row, col) else ""
                    for col in range(self.table.columnCount())
                ])

        self.app.log(f"已导出 {self.table.rowCount()} 行到 {path}")
        return path

    def update_filter(self, text):
        self.filter_ids = parse_id_filter(text)

    def toggle_pause(self, paused):
        if paused:
            self.held = 0
            self.pause_hint.setText("已暂停")
            self.pause.setToolTip("")
        else:
            if self.held:
                self.app.log(f"恢复显示，暂停期间到达 {self.held} 帧（未保留）")
            self.held = 0
            self.pause_hint.setText("")

    def reset_counters(self):
        self.filtered_out = 0
        self.held = 0
        self.counts.clear()
        self.count_label.setText("")
        self.pause_hint.setText("已暂停" if self.pause.isChecked() else "")

    def bump_count(self, frame_id, n=1):
        # 按 ID 计数在过滤之前：它反映的是总线上的真实分布，
        # 被过滤掉的报文同样占带宽，不能不计。
        # MQTT 上行的 n 是窗口内聚合帧数，按 n 累加才等价于「总线上出现过多少帧」
        self.counts[frame_id] = self.counts.get(frame_id, 0) + n
        parts = [f"0x{key:03X}×{value}" for key, value in sorted(self.counts.items())]
        self.count_label.setText("  ".join(parts[-4:]))

    def start_mqtt(self):
        from canstudio.uplink import UplinkSource, parse_broker

        host, port = parse_broker(self.broker.text())
        topic = self.topic_edit.text().strip() or "gw/can"

        def on_frame(frame):
            # paho 的回调在网络线程里，统一经信号回界面线程
            self.frame_seen.emit((time.time(), frame.frame_id, frame.data,
                                  False, frame.count))

        def on_state(text):
            self.app.post(lambda: self.app.log(text))

        source = UplinkSource(host, port, topic, on_frame=on_frame, on_state=on_state)
        try:
            source.start()
        except Exception as exc:
            self.app.log(f"上行连接失败：{exc}")
            return

        self._uplink = source
        self._stop = False
        self.toggle.setText("停止")
        self.app.log(f"订阅上行 {host}:{port} {topic}")

    def stop_source(self):
        if self._uplink is not None:
            self._uplink.stop()
            self.app.log(f"上行已断开（收到 {self._uplink.received} 条，"
                         f"丢弃 {self._uplink.dropped} 条）")
            self._uplink = None

    # ---------------- 发送 ----------------

    def send_frame(self):
        """发一帧原始报文。只对 CAN 接口有效，MQTT 是上行。"""
        if self.source.currentData() == "mqtt":
            self.app.log("MQTT 数据源只能收不能发，发送需要 CAN 接口")
            return

        if self._monitor is None:
            self.app.log("先点「开始」打开一条 CAN 接口，再发送")
            return

        try:
            can_id = int(self.tx_id.text(), 0)
        except ValueError:
            self.app.log("发送 ID 必须是数值，例如 0x7E0")
            return

        text = self.tx_data.text().replace(" ", "").replace(",", "")
        try:
            data = bytes.fromhex(text)
        except ValueError:
            self.app.log("数据必须是十六进制字节，例如 02 10 03")
            return

        if len(data) > 8:
            self.app.log(f"经典 CAN 单帧上限 8 字节，给了 {len(data)} 字节")
            return

        try:
            self._monitor.send(can_id, data)
        except Exception as exc:
            self.app.log(f"发送失败：{exc}")
            return

        self.tx_sent += 1
        self.tx_count.setText(f"已发 {self.tx_sent} 帧")
        self.app.log(f"发送 0x{can_id:03X} [{len(data)}] {data.hex(' ').upper()}")

    def append_row(self, item):
        if len(item) >= 5:
            timestamp, frame_id, data, extended, count = item[:5]
        else:
            timestamp, frame_id, data, extended = item
            count = 1

        self.bump_count(frame_id, count)

        if self.filter_ids and frame_id not in self.filter_ids:
            self.filtered_out += 1
            return

        if self.pause.isChecked():
            self.held += 1
            self.pause_hint.setText(f"已暂停（已到达 {self.held} 帧）")
            return

        decode = self.db.decode(frame_id, data) if self.db is not None else None

        name = decode.name if decode is not None and decode.name else ""
        if self.db is not None and decode is None:
            name = "（DBC 无此报文）"

        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(format_timestamp(timestamp)))
        id_text = f"0x{frame_id:08X}" if extended else f"0x{frame_id:03X}"
        self.table.setItem(row, 1, QTableWidgetItem(id_text))
        if count > 1:
            name = f"{name} ×{count}" if name else f"×{count}"
        self.table.setItem(row, 2, QTableWidgetItem(name))
        self.table.setItem(row, 3, QTableWidgetItem(" ".join(f"{b:02X}" for b in data)))
        self.table.setItem(row, 4, QTableWidgetItem(decode.summary() if decode else ""))

        if decode is not None and not decode.error:
            for name, value, _unit in decode.signals:
                key = self.series_key(frame_id, name)
                if self.chart.series(key) is not None:
                    self.chart.feed(key, timestamp, value)

        if row > 200:
            self.table.removeRow(0)
        self.table.scrollToBottom()


class HistoryPage(Page):
    """网关数据的历史视图。

    实时页面看到的是「最近一次变化」，这里看到的是「过去一段时间怎么走的」。
    数据来自 record 落下的 SQLite —— 两边共用同一个库文件。
    """

    title = "历史"

    DEFAULT_DBC = MonitorPage.DEFAULT_DBC

    def __init__(self, app):
        super().__init__(app)

        self.db_path = QLineEdit("gateway.db")
        open_button = QPushButton("打开")
        open_button.clicked.connect(self.reload)
        browse = QPushButton("…")
        browse.setMaximumWidth(30)
        browse.clicked.connect(self.browse)

        self.window_box = QComboBox()
        self.window_box.addItem("最近 1 小时", 1.0)
        self.window_box.addItem("最近 24 小时", 24.0)
        self.window_box.addItem("全部", 0.0)
        self.window_box.setCurrentIndex(2)
        self.window_box.currentIndexChanged.connect(self.reload)

        self.apply_filter = QPushButton("应用")
        self.apply_filter.clicked.connect(self.reload)

        self.summary_label = QLabel("尚未打开数据库")
        self.summary_label.setStyleSheet("color: gray")

        self.table = make_table(["ID", "报文", "消息", "帧数", "最后时刻", "最后值"])

        self.chart = TrendChart(window_s=3600.0, refresh_ms=200)
        self.dbc_path = QLineEdit()
        if os.path.exists(self.DEFAULT_DBC):
            self.dbc_path.setText(os.path.normpath(self.DEFAULT_DBC))
            self.dbc = None
            try:
                self.dbc = SignalDatabase.load(self.dbc_path.text())
            except Exception:
                self.dbc = None
        else:
            self.dbc = None

        top = QHBoxLayout()
        top.addWidget(QLabel("数据库"))
        top.addWidget(self.db_path)
        top.addWidget(browse)
        top.addWidget(open_button)
        top.addWidget(self.window_box)
        top.addWidget(self.apply_filter)
        top.addStretch(1)

        body = QSplitter(Qt.Vertical)
        body.addWidget(self.table)
        chart_box = QWidget()
        chart_layout = QVBoxLayout(chart_box)
        chart_layout.setContentsMargins(0, 4, 0, 0)
        chart_layout.addWidget(QLabel("选中一行，画它的第一个数值信号"))
        chart_layout.addWidget(self.chart)
        body.addWidget(chart_box)
        body.setSizes([300, 240])

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.summary_label)
        layout.addWidget(body)

        self.table.itemSelectionChanged.connect(self.plot_selected)
        self._rows = []

    # ---------------- 数据 ----------------

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择数据库", "", "SQLite (*.db *.sqlite);;所有文件 (*)")
        if path:
            self.db_path.setText(path)
            self.reload()

    def reload(self):
        path = self.db_path.text().strip()
        if not path or not os.path.exists(path):
            self.summary_label.setText(f"数据库不存在：{path}")
            return

        hours = self.window_box.currentData()
        since = time.time() - hours * 3600 if hours else None

        try:
            with HistoryStore(path, wal=False) as store:
                rows = store.summary(since=since)
                messages = store.count(since=since)
                frames = store.total_frames(since=since)
        except Exception as exc:
            self.summary_label.setText(f"打开失败：{exc}")
            return

        self._rows = rows
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            name, value = "", ""
            if self.dbc is not None:
                decoded = self.dbc.decode(row["can_id"], row["last_data"])
                if decoded is not None:
                    name, value = decoded.name, decoded.summary()

            cells = [f"0x{row['can_id']:03X}", name, str(row["messages"]),
                     str(row["frames"]), format_timestamp(row["last_ts"]), value]
            for column, text in enumerate(cells):
                self.table.setItem(index, column, QTableWidgetItem(text))

        span = f"{messages} 条消息 / {frames} 帧"
        self.summary_label.setText(f"{path}：{span}，{len(rows)} 个 ID")

    def plot_selected(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        if not rows or self.dbc is None:
            return

        row = self._rows[rows[0]]
        message = self.dbc.message(row["can_id"])
        if message is None:
            return

        self.chart.clear_series()
        self.chart.window_s = 3600.0

        # 只画第一个数值信号：历史页不提供逐信号选择，避免控件堆成一片
        target = None
        for signal in message.signals:
            target = signal.name
            break
        if target is None:
            return

        key = f"{row['can_id']:03X}.{target}"
        self.chart.add_series(key, f"{message.name}.{target}")

        try:
            with HistoryStore(self.db_path.text().strip(), wal=False) as store:
                series = store.series(row["can_id"])
        except Exception as exc:
            self.app.log(f"读取历史失败：{exc}")
            return

        if series and len(series) > 1:
            span = series[-1][0] - series[0][0]
            self.chart.window_s = max(1.0, span * 1.05)

        for ts, data in series:
            decoded = self.dbc.decode(row["can_id"], data)
            if decoded is None:
                continue
            for name, value, _unit in decoded.signals:
                if name == target:
                    self.chart.feed(key, ts, value)
                    break

        self.app.log(f"历史 {message.name}.{target}：{len(series)} 个点")

    def on_enter(self):
        if self.table.rowCount() == 0:
            self.reload()
