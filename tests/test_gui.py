"""界面冒烟测试：离屏构建窗口，注入假 ECU，点按钮验证表格被填写。

不需要显示器，也不需要 CAN 接口 —— QT_QPA_PLATFORM=offscreen 让 Qt 在没有
X11 的机器上也能跑完整的事件循环，这样界面代码就不是「写完没跑过」。
"""
import os
import sys
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
for candidate in (os.environ.get("CANSTUDIO_PYLIB"), "/home/dikl/work/.pylibs"):
    if candidate and os.path.isdir(candidate):
        sys.path.insert(0, candidate)
        break

try:
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

from fake_ecu import ScriptedEcu, negative

from canstudio.uds import UdsClient

try:
    import cantools  # noqa: F401
    HAVE_CANTOOLS = True
except ImportError:
    HAVE_CANTOOLS = False


def ecu_handler(request):
    sid = request[0]
    if sid == 0x22:
        did = int.from_bytes(request[1:3], "big")
        if did == 0xF190:
            vin = b"LSVAA1234567890AB"
            return bytes([0x62, 0xF1, 0x90]) + vin
        if did == 0x0101:
            return b"\x62\x01\x01\x0E\x4C"
        if did == 0x0302:
            return b"\x62\x03\x02\x00\x01\x00"
        if did == 0x0301:
            # 刷写摘要：CRC32(4) + 长度(4)，都是大端
            return b"\x62\x03\x01" + (0x11223344).to_bytes(4, "big") \
                + (2048).to_bytes(4, "big")
        return negative(request, 0x31)
    if sid == 0x19:
        # 请求长度按 ISO 14229-1 校验：0x19 04/06 都是 19 + 子功能 + DTC3 + 记录号，
        # 少一个字节服务器会回 0x13。假 ECU 不校验长度就测不出这类错。
        if request[1] in (0x04, 0x06) and len(request) != 6:
            return negative(request, 0x13)
        if request[1] == 0x01:
            # 59 01 <可用掩码> <DTC 格式> <条数>
            return bytes([0x59, 0x01, 0xFF, 0x01, 0x00, 0x01])
        if request[1] == 0x0A:
            return bytes([0x59, 0x0A, 0xFF, 0xC1, 0x00, 0x87, 0x00])
        if request[1] == 0x02:
            return bytes([0x59, 0x02, 0xFF, 0xC1, 0x00, 0x87, 0x26])
        if request[1] == 0x03:
            return bytes([0x59, 0x03, 0xC1, 0x00, 0x87, 0x01])
        if request[1] == 0x06:
            # 59 06 <DTC3> <status> <record> <ext10>（发生次数 + 老化 + 两个时刻）
            ext = bytes([3, 7]) + (1000).to_bytes(4, "little") \
                + (5000).to_bytes(4, "little")
            return bytes([0x59, 0x06, 0xC1, 0x00, 0x87, 0x26, 0x01]) + ext
        if request[1] == 0x04:
            # 59 04 <DTC3> <status> <record> <count> <DID 0001> <data>
            return bytes([0x59, 0x04, 0xC1, 0x00, 0x87, 0x26, 0x01,
                          1, 0x00, 0x01, 0xAA, 0x08, 0x00, 0x00, 0xF8])
        if request[1] == 0x05:
            return bytes([0x59, 0x05, 0x01, 0xC1, 0x00, 0x87, 0x26,
                          1, 0x00, 0x01, 0xAA, 0x08, 0x00, 0x00, 0xF8])
        return negative(request, 0x12)
    if sid == 0x27:
        # 种子固定，钥匙不校验：验的是「发种子 → 回钥匙 → 正响应」这条流程
        if request[1] == 0x01:
            return bytes([0x67, 0x01, 0x11, 0x22, 0x33, 0x44])
        return bytes([0x67, request[1]])
    if sid == 0x3E:
        # 抑制正响应时服务器不回
        return None
    if sid == 0x11:
        return bytes([0x51, request[1] if len(request) > 1 else 0x01])
    if sid == 0x10:
        return b"\x50" + request[1:2] + b"\x00\x32\x13\x88"
    if sid == 0x14:
        return b"\x54"
    return negative(request, 0x11)


def wait_for(app, condition, timeout=5.0):
    """转事件循环直到条件成立。QThread 的结果要靠事件循环送回来。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return condition()


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class MainWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from gui.main_window import MainWindow

        self.window = MainWindow()
        self.window.set_client(UdsClient(ScriptedEcu(ecu_handler)))
        self.pages = {page.title: page for page in self.window.pages}

    def tearDown(self):
        self.window.set_client(None)
        self.window.close()

    def test_all_pages_present(self):
        self.assertEqual([p.title for p in self.window.pages],
                         ["连接", "会话", "数据标识", "故障码", "刷写", "报文监视", "历史"])
        self.assertEqual(self.window.nav.count(), 7)

    def test_requires_connection_first(self):
        self.window.set_client(None)
        self.pages["故障码"].read()
        self.assertIn("请先在「连接」页建立连接",
                      self.window.log_view.toPlainText())

    def test_did_page_fills_table(self):
        page = self.pages["数据标识"]
        page.read_all.click()

        did_row = next(i for i, spec in enumerate(page.specs) if spec.did == 0x0101)
        ok = wait_for(self.app, lambda: page.table.item(did_row, 2).text() != "—")
        self.assertTrue(ok, "DID value never arrived")
        self.assertIn("3660 mV", page.table.item(did_row, 2).text())

    def test_did_page_decodes_vin(self):
        page = self.pages["数据标识"]
        page.read_all.click()

        row = next(i for i, spec in enumerate(page.specs) if spec.did == 0xF190)
        self.assertTrue(wait_for(self.app, lambda: page.table.item(row, 2).text() != "—"))
        self.assertEqual(page.table.item(row, 2).text(), "LSVAA1234567890AB")

    def test_dtc_page_lists_faults(self):
        page = self.pages["故障码"]
        page.read_button.click()

        self.assertTrue(wait_for(self.app, lambda: page.table.rowCount() > 0))
        self.assertEqual(page.table.item(0, 0).text(), "U010087")
        self.assertEqual(page.table.item(0, 1).text(), "0x26")
        self.assertIn("pending", page.table.item(0, 2).text())

    def test_dtc_status_column_lists_every_set_bit(self):
        """0x26 = 0x02 + 0x04 + 0x20，三位都要出现，不能只留一句概述。"""
        page = self.pages["故障码"]
        page.read_button.click()

        self.assertTrue(wait_for(self.app, lambda: page.table.rowCount() > 0))
        bits = page.table.item(0, 2).text()
        for name in ("testFailedThisCycle", "pending", "failedSinceClear"):
            self.assertIn(name, bits)

    def test_dtc_detail_fills_extended_and_snapshot(self):
        """详情同时填两列：扩展数据回答「发生几次」，快照回答「当时工况」。"""
        page = self.pages["故障码"]
        page.read_button.click()
        self.assertTrue(wait_for(self.app, lambda: page.table.rowCount() > 0))

        page.detail_button.click()
        self.assertTrue(wait_for(
            self.app, lambda: page.table.item(0, 3).text() != "—"))

        self.assertIn("3 次", page.table.item(0, 3).text())
        self.assertIn("老化 7", page.table.item(0, 3).text())
        self.assertIn("故障上下文", page.table.item(0, 4).text())

        log = self.window.log_view.toPlainText()
        self.assertIn("0x0001", log, "快照里的 DID 应当被解码后打印")

    def test_supported_list_reports_mask_and_codes(self):
        """0x19 0A 列「支持哪些」，与 0x19 02「当前置位哪些」是两件事。"""
        page = self.pages["故障码"]
        page.support_button.click()

        self.assertTrue(wait_for(self.app, lambda: page.table.rowCount() > 0))
        self.assertIn("0xFF", page.avail_label.text())
        self.assertIn("支持 1 条", page.avail_label.text())
        self.assertEqual(page.table.item(0, 0).text(), "U010087")
        self.assertEqual(page.table.item(0, 1).text(), "0x00",
                         "支持列表里的状态是 0：支持但不一定置位")

    def test_dtc_clear_needs_confirmation(self):
        page = self.pages["故障码"]
        asked = []

        def refuse(text):
            asked.append(text)
            return False

        page.confirm = refuse
        page.clear()

        self.assertEqual(len(asked), 1)
        self.assertIn("已取消清除", self.window.log_view.toPlainText())

    def test_flash_page_rejects_missing_file(self):
        page = self.pages["刷写"]
        page.path.setText("/nonexistent/firmware.hex")
        page.run_flash()

        self.assertIn("读取固件失败", self.window.log_view.toPlainText())
        self.assertTrue(page.start.isEnabled(), "start button must stay usable")

    def test_flash_failure_resets_ecu(self):
        """失败后复位：把 ECU 从编程会话里拉回默认会话，才谈得上重来。"""
        page = self.pages["刷写"]
        page.on_failed("transfer aborted")

        self.assertTrue(wait_for(
            self.app, lambda: "已发送复位" in self.window.log_view.toPlainText()))

    def test_flash_failure_reset_can_be_disabled(self):
        page = self.pages["刷写"]
        page.reset_on_fail.setChecked(False)
        page.on_failed("transfer aborted")

        self.assertNotIn("已发送复位", self.window.log_view.toPlainText())

    def test_flash_digest_compares_both_fields(self):
        """摘要比对要同时看 CRC32 与长度，只比 CRC 会漏掉截断。"""
        from canstudio.flash import FlashResult

        page = self.pages["刷写"]
        result = FlashResult(9, 2048, 0x11223344, 0x11223344, 0.1)

        page.on_digest(result, (0x11223344, 2048))
        self.assertIn("摘要一致", self.window.log_view.toPlainText())

        page.on_digest(result, (0x11223344, 1024))
        self.assertIn("摘要不一致", self.window.log_view.toPlainText())

    def test_flash_reads_digest_from_ecu(self):
        from canstudio.flash import FlashResult

        page = self.pages["刷写"]
        result = FlashResult(9, 2048, 0x11223344, None, 0.1)
        page.read_digest(result)

        self.assertTrue(wait_for(
            self.app, lambda: "摘要一致" in self.window.log_view.toPlainText()))

    def test_monitor_requires_connection(self):
        self.window.set_client(None)
        self.pages["报文监视"].toggle_capture()
        self.assertIn("先连接", self.window.log_view.toPlainText())

    # ---------------- 会话 / 安全访问 / 保活 ----------------

    def test_session_page_requires_connection(self):
        self.window.set_client(None)
        self.pages["会话"].session_button.click()
        self.assertIn("请先在「连接」页建立连接",
                      self.window.log_view.toPlainText())

    def test_session_switch_reports_state(self):
        page = self.pages["会话"]
        page.session_box.setCurrentIndex(page.session_box.findData(0x03))
        page.session_button.click()

        self.assertTrue(wait_for(
            self.app, lambda: "扩展会话" in page.session_state.text()))
        self.assertIn("会话切换：扩展会话", self.window.log_view.toPlainText())

    def test_switch_session_clears_unlock(self):
        """切会话清零解锁状态 —— 服务器行为，界面必须跟着变。"""
        page = self.pages["会话"]
        page.unlock_button.click()
        self.assertTrue(wait_for(self.app, lambda: page.unlocked == 1))

        page.session_button.click()
        self.assertTrue(wait_for(self.app, lambda: page.unlocked is None))
        self.assertEqual(page.unlock_state.text(), "未解锁")

    def test_keepalive_sends_3e_and_stops(self):
        page = self.pages["会话"]
        ecu = self.window.client.link

        page.ka_interval.setValue(500)
        page.keepalive.setChecked(True)
        self.assertTrue(page.timer.isActive())

        self.assertTrue(wait_for(self.app, lambda: page.ping_count >= 1, timeout=3))
        self.assertTrue(
            any(frame[:1] == b"\x3e" for frame in ecu.sent),
            "保活应当发出 0x3E 请求")

        page.keepalive.setChecked(False)
        self.assertFalse(page.timer.isActive())


if __name__ == "__main__":
    unittest.main(verbosity=2)


DBC_TEXT = """
VERSION ""

NS_ :

BS_:

BU_: Node

BO_ 384 NodeStatus: 8 Node
 SG_ NodeState : 0|8@1+ (1,0) [0|3] "" Node
 SG_ BusOffCnt : 8|16@1+ (1,0) [0|65535] "" Node

BO_ 512 PackData: 8 Node
 SG_ PackVoltage : 0|16@1+ (0.01,0) [0|655.35] "V" Node
 SG_ Soc : 32|8@1+ (1,0) [0|100] "%" Node
"""


class FakeMonitor:
    """按脚本吐帧的监视器，read() 空了就稍等一下，避免空转。"""

    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []
        self.closed = False

    def read(self, timeout_s):
        if self.frames:
            return self.frames.pop(0)
        time.sleep(0.02)
        return None

    def send(self, can_id, data, extended=False):
        self.sent.append((can_id, bytes(data), bool(extended)))

    def close(self):
        self.closed = True


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
@unittest.skipUnless(HAVE_CANTOOLS, "cantools not installed")
class MonitorPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import tempfile

        from gui.main_window import MainWindow

        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".dbc", delete=False)
        self.tmp.write(DBC_TEXT)
        self.tmp.close()

        self.window = MainWindow()
        self.window.set_client(UdsClient(ScriptedEcu(ecu_handler)))
        self.page = {p.title: p for p in self.window.pages}["报文监视"]

    def tearDown(self):
        self.page._stop = True
        self.window.runner.wait_all(2000)
        self.window.set_client(None)
        self.window.close()
        os.unlink(self.tmp.name)

    def start_with(self, frames):
        monitor = FakeMonitor(frames)
        self.page._monitor_factory = lambda channel: monitor
        self.page.toggle_capture()
        return monitor

    def test_dbc_loaded_from_path(self):
        self.page.dbc_path.setText(self.tmp.name)
        self.page.load_dbc()
        self.assertIsNotNone(self.page.db)
        self.assertEqual(len(self.page.db), 2)

    def test_frames_are_decoded_in_table(self):
        self.page.dbc_path.setText(self.tmp.name)
        self.page.load_dbc()

        self.start_with([
            (1000.0, 0x180, bytes([2, 0x01, 0x00, 0, 0, 0, 0, 0]), False),
            (1001.0, 0x200, bytes([0xF8, 0x13, 0, 0, 87, 0, 0, 0]), False),
        ])

        self.assertTrue(wait_for(self.app, lambda: self.page.table.rowCount() == 2))
        table = self.page.table

        self.assertEqual(table.item(0, 1).text(), "0x180")
        self.assertEqual(table.item(0, 2).text(), "NodeStatus")
        self.assertIn("NodeState=2", table.item(0, 4).text())
        self.assertIn("BusOffCnt=1", table.item(0, 4).text())

        self.assertEqual(table.item(1, 2).text(), "PackData")
        self.assertIn("PackVoltage=51.12 V", table.item(1, 4).text())
        self.assertIn("Soc=87 %", table.item(1, 4).text())

    def test_unknown_id_is_marked_but_shown(self):
        self.page.dbc_path.setText(self.tmp.name)
        self.page.load_dbc()

        self.start_with([(1000.0, 0x555, bytes(8), False)])

        self.assertTrue(wait_for(self.app, lambda: self.page.table.rowCount() == 1))
        self.assertEqual(self.page.table.item(0, 2).text(), "（DBC 无此报文）")
        self.assertEqual(self.page.table.item(0, 4).text(), "")

    def test_without_dbc_only_raw_bytes(self):
        self.page.dbc_path.setText("")
        self.page.db = None

        self.start_with([(1000.0, 0x180, bytes([1, 2, 3]), False)])

        self.assertTrue(wait_for(self.app, lambda: self.page.table.rowCount() == 1))
        self.assertEqual(self.page.table.item(0, 3).text(), "01 02 03")
        self.assertEqual(self.page.table.item(0, 4).text(), "")

    def test_stop_closes_monitor(self):
        monitor = self.start_with([])
        self.page.toggle_capture()          # 第二次点击 = 停止
        self.assertEqual(self.page.toggle.text(), "开始")
        self.assertTrue(wait_for(self.app, lambda: monitor.closed))

    def test_monitor_interface_overrides_connection(self):
        """监视接口与 UDS 连接分开：诊断在 vcan0，节点周期帧在 vcan1。"""
        seen = {}

        def factory(channel):
            seen["channel"] = channel
            return FakeMonitor([])

        self.page._monitor_factory = factory
        self.page.iface_edit.setText("vcan1")
        self.page.toggle_capture()

        self.assertEqual(seen.get("channel"), "vcan1")
        self.assertIn("监视 vcan1", self.window.log_view.toPlainText())

    def test_monitor_without_connection_uses_typed_interface(self):
        """没有 UDS 连接也能单独看总线，只要接口填了。"""
        self.window.set_client(None)
        seen = {}

        def factory(channel):
            seen["channel"] = channel
            return FakeMonitor([])

        self.page._monitor_factory = factory
        self.page.iface_edit.setText("vcan0")
        self.page.toggle_capture()

        self.assertEqual(seen.get("channel"), "vcan0")
        self.assertNotIn("先连接", self.window.log_view.toPlainText())

    def test_export_rows_writes_current_table(self):
        self.page.dbc_path.setText(self.tmp.name)
        self.page.load_dbc()

        self.start_with([
            (1000.0, 0x180, bytes([2, 0x01, 0x00, 0, 0, 0, 0, 0]), False),
            (1001.0, 0x200, bytes([0xF8, 0x13, 0, 0, 87, 0, 0, 0]), False),
        ])
        self.assertTrue(wait_for(self.app, lambda: self.page.table.rowCount() == 2))

        path = self.tmp.name + ".csv"
        try:
            self.page.export_rows(path)

            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()

            self.assertEqual(lines[0].split(","), ["时刻", "ID", "报文", "字节", "解析"])
            self.assertIn("0x180", lines[1])
            self.assertIn("PackData", lines[2])
        finally:
            if os.path.exists(path):
                os.unlink(path)

    # ---------------- 发送 ----------------

    def test_send_requires_open_monitor(self):
        self.window.set_client(None)
        self.page.send_frame()
        self.assertIn("先点「开始」", self.window.log_view.toPlainText())

    def test_send_writes_frame(self):
        monitor = self.start_with([])

        self.page.tx_id.setText("0x7E0")
        self.page.tx_data.setText("02 10 03")
        self.page.send_button.click()

        self.assertEqual(monitor.sent, [(0x7E0, b"\x02\x10\x03", False)])
        self.assertIn("已发 1 帧", self.page.tx_count.text())
        self.assertIn("发送 0x7E0 [3] 02 10 03", self.window.log_view.toPlainText())

    def test_send_rejects_oversize(self):
        monitor = self.start_with([])

        self.page.tx_data.setText("00 01 02 03 04 05 06 07 08")
        self.page.send_button.click()

        self.assertEqual(monitor.sent, [])
        self.assertIn("上限 8 字节", self.window.log_view.toPlainText())

    def test_send_refuses_mqtt_source(self):
        self.page.source.setCurrentIndex(1)          # 网关 MQTT
        self.page.send_button.click()

        self.assertIn("只能收不能发", self.window.log_view.toPlainText())


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class DidTablePageTest(unittest.TestCase):
    """DID 表可换、可周期读取 —— 这两条是「换个 ECU 不用改源码」的前提。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import tempfile

        from gui.main_window import MainWindow

        payload = {
            "ecu": "测试 ECU",
            "dids": [
                {"id": "0x0101", "name": "电池电压", "length": 2, "decode": "millivolt"},
                {"id": "0x0201", "name": "过压阈值", "length": 1, "decode": "uint8",
                 "writable": True, "session": "extended"},
            ],
        }
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                             encoding="utf-8")
        import json
        json.dump(payload, handle, ensure_ascii=False)
        handle.close()
        self.config = handle.name

        self.window = MainWindow()
        self.window.set_client(UdsClient(ScriptedEcu(ecu_handler)))
        self.page = {p.title: p for p in self.window.pages}["数据标识"]

    def tearDown(self):
        self.page.stop_polling()
        self.window.runner.wait_all(2000)
        self.window.set_client(None)
        self.window.close()
        os.unlink(self.config)

    def test_default_table_is_builtin(self):
        self.assertEqual(self.page.table.rowCount(), len(self.window.did_table))
        self.assertIn("内置表", self.page.table_path.text())

    def test_switch_table_rebuilds_rows(self):
        self.assertTrue(self.page.apply_table(self.config))

        self.assertEqual(self.page.table.rowCount(), 2)
        self.assertEqual(self.page.table.item(0, 0).text(), "电池电压")
        self.assertEqual(self.page.table.item(1, 4).text(), "可写")
        self.assertIn(self.config, self.page.table_path.text())

    def test_read_records_cost_per_did(self):
        """耗时单列：同一条总线上 3 ms 与 300 ms 是两种问题。"""
        self.page.read_all.click()

        row = next(i for i, spec in enumerate(self.page.specs) if spec.did == 0x0101)
        self.assertTrue(wait_for(
            self.app, lambda: self.page.table.item(row, 3).text() != "—"))
        self.assertIn("ms", self.page.table.item(row, 3).text())

    def test_export_rows_writes_csv(self):
        self.page.read_all.click()
        row = next(i for i, spec in enumerate(self.page.specs) if spec.did == 0x0101)
        self.assertTrue(wait_for(
            self.app, lambda: self.page.table.item(row, 2).text() != "—"))

        path = self.config + ".csv"
        try:
            self.page.export_rows(path)

            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()

            self.assertEqual(lines[0].split(","), ["名称", "DID", "值", "耗时", "属性"])
            self.assertTrue(any("0x0101" in line for line in lines[1:]))
            self.assertTrue(any("3660 mV" in line for line in lines[1:]))
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def test_broken_table_keeps_previous(self):
        before = self.page.table.rowCount()

        self.assertFalse(self.page.apply_table("/nonexistent/table.json"))
        self.assertEqual(self.page.table.rowCount(), before)
        self.assertIn("DID 表载入失败", self.window.log_view.toPlainText())

    def test_polling_fills_values_and_stops(self):
        self.page.apply_table(self.config)
        self.page.interval.setValue(0.2)
        self.page.poll.setChecked(True)

        self.assertTrue(self.page.timer.isActive())
        self.assertTrue(wait_for(
            self.app, lambda: self.page.table.item(0, 2).text() != "—"))
        self.assertIn("3660 mV", self.page.table.item(0, 2).text())

        self.page.poll.setChecked(False)
        self.assertFalse(self.page.timer.isActive())

    def test_polling_requires_connection(self):
        self.window.set_client(None)
        self.page.poll.setChecked(True)

        self.assertFalse(self.page.poll.isChecked(), "无连接时不该真的开起来")
        self.assertFalse(self.page.timer.isActive())
        self.assertIn("先连接再开周期读取", self.window.log_view.toPlainText())

    def test_disconnect_stops_polling(self):
        self.page.apply_table(self.config)
        self.page.poll.setChecked(True)
        self.assertTrue(self.page.timer.isActive())

        self.window.set_client(None)
        self.assertFalse(self.page.timer.isActive(), "断开后必须停掉定时器")


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
@unittest.skipUnless(HAVE_CANTOOLS, "cantools not installed")
class MonitorFilterTest(unittest.TestCase):
    """过滤与暂停：0x181 每 20ms 一帧，不筛会把 0x180 淹掉。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from gui.main_window import MainWindow

        self.window = MainWindow()
        self.window.set_client(UdsClient(ScriptedEcu(ecu_handler)))
        self.page = {p.title: p for p in self.window.pages}["报文监视"]

    def tearDown(self):
        self.page._stop = True
        self.window.runner.wait_all(2000)
        self.window.set_client(None)
        self.window.close()

    def push(self, frame_id, payload=b"\x01"):
        self.page.append_row((1000.0, frame_id, payload, False))

    def test_filter_keeps_only_listed_ids(self):
        self.page.id_filter.setText("0x180")
        self.push(0x180)
        self.push(0x181)
        self.push(0x200)
        self.push(0x180)

        self.assertEqual(self.page.table.rowCount(), 2)
        self.assertEqual(self.page.table.item(0, 1).text(), "0x180")
        self.assertEqual(self.page.filtered_out, 2)

    def test_multiple_ids(self):
        self.page.id_filter.setText("0x180, 0x181")
        for frame_id in (0x180, 0x181, 0x200):
            self.push(frame_id)

        self.assertEqual(self.page.table.rowCount(), 2)

    def test_clearing_filter_shows_everything_again(self):
        self.page.id_filter.setText("0x180")
        self.push(0x181)
        self.assertEqual(self.page.table.rowCount(), 0)

        self.page.id_filter.setText("")
        self.push(0x181)
        self.assertEqual(self.page.table.rowCount(), 1)

    def test_pause_holds_rows_but_counts_frames(self):
        self.page.pause.setChecked(True)
        self.push(0x180)
        self.push(0x180)

        self.assertEqual(self.page.table.rowCount(), 0, "暂停期间不该插行")
        self.assertEqual(self.page.held, 2)
        self.assertIn("2 帧", self.page.pause_hint.text())

        self.page.pause.setChecked(False)
        self.push(0x180)
        self.assertEqual(self.page.table.rowCount(), 1, "恢复后应当继续插行")
        self.assertIn("2 帧", self.window.log_view.toPlainText())

    def test_pause_takes_precedence_over_filter(self):
        self.page.id_filter.setText("0x180")
        self.page.pause.setChecked(True)
        self.push(0x181)      # 被过滤掉，不该计入暂停计数
        self.push(0x180)      # 命中过滤但被暂停

        self.assertEqual(self.page.filtered_out, 1)
        self.assertEqual(self.page.held, 1)

    def test_clear_resets_counters(self):
        self.page.pause.setChecked(True)
        self.push(0x180)
        self.page.clear_rows()
        self.assertEqual(self.page.held, 0)


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
@unittest.skipUnless(HAVE_CANTOOLS, "cantools not installed")
class MonitorDisplayTest(unittest.TestCase):
    def setUp(self):
        from gui.main_window import MainWindow

        self.app = QApplication.instance() or QApplication([])
        self.window = MainWindow()
        self.window.set_client(UdsClient(ScriptedEcu(ecu_handler)))
        self.page = {p.title: p for p in self.window.pages}["报文监视"]

    def tearDown(self):
        self.page._stop = True
        self.window.runner.wait_all(2000)
        self.window.set_client(None)
        self.window.close()

    def test_timestamp_shows_milliseconds(self):
        self.page.append_row((1000.25, 0x180, b"\x01", False))
        self.assertRegex(self.page.table.item(0, 0).text(), r"\.\d{3}$")

    def test_counts_ignore_filter(self):
        # 计数反映总线真实分布，被过滤掉的帧也要算进去
        self.page.id_filter.setText("0x180")
        for _ in range(3):
            self.page.append_row((1000.0, 0x181, b"\x01", False))
        self.page.append_row((1000.0, 0x180, b"\x01", False))

        self.assertEqual(self.page.table.rowCount(), 1)
        self.assertEqual(self.page.counts, {0x181: 3, 0x180: 1})
        self.assertIn("0x181×3", self.page.count_label.text())

    def test_clear_resets_counts(self):
        self.page.append_row((1000.0, 0x181, b"\x01", False))
        self.page.clear_rows()
        self.assertEqual(self.page.counts, {})
        self.assertEqual(self.page.count_label.text(), "")


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
@unittest.skipUnless(HAVE_CANTOOLS, "cantools not installed")
class MonitorChartTest(unittest.TestCase):
    """表格看「有没有动」，曲线看「往哪动」。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import tempfile

        from gui.main_window import MainWindow

        handle = tempfile.NamedTemporaryFile("w", suffix=".dbc", delete=False,
                                             encoding="utf-8")
        handle.write(DBC_TEXT)
        handle.close()
        self.dbc = handle.name

        self.window = MainWindow()
        self.window.set_client(UdsClient(ScriptedEcu(ecu_handler)))
        self.page = {p.title: p for p in self.window.pages}["报文监视"]
        self.page.dbc_path.setText(self.dbc)
        self.page.load_dbc()

    def tearDown(self):
        self.page._stop = True
        self.page.chart._timer.stop()
        self.window.runner.wait_all(2000)
        self.window.set_client(None)
        self.window.close()
        os.unlink(self.dbc)

    def select(self, frame_id, signal_name):
        for index in range(self.page.signal_combo.count()):
            if self.page.signal_combo.itemData(index) == (frame_id, signal_name):
                self.page.signal_combo.setCurrentIndex(index)
                return
        self.fail(f"下拉框里没有 0x{frame_id:03X}.{signal_name}")

    def test_combo_is_filled_from_dbc(self):
        items = [self.page.signal_combo.itemData(i)
                 for i in range(self.page.signal_combo.count())]
        self.assertIn((0x180, "NodeState"), items)
        self.assertIn((0x200, "PackVoltage"), items)

    def test_toggle_adds_and_removes_series(self):
        self.select(0x180, "NodeState")
        self.page.chart_button.click()
        self.assertEqual(self.page.chart.series_keys(), ["180.NodeState"])

        self.page.chart_button.click()
        self.assertEqual(self.page.chart.series_keys(), [])

    def test_frames_feed_the_chart(self):
        self.select(0x200, "PackVoltage")
        self.page.chart_button.click()

        for i in range(5):
            self.page.append_row((1000.0 + i * 0.1, 0x200,
                                  bytes([0xF8 + i, 0x13, 0, 0, 87, 0, 0, 0]), False))

        series = self.page.chart.series("200.PackVoltage")
        self.assertEqual(len(series.points), 5)
        self.assertAlmostEqual(series.latest(), 51.12 + i * 0.01, places=2)

    def test_unselected_signals_do_not_accumulate(self):
        self.select(0x200, "Soc")
        self.page.chart_button.click()

        self.page.append_row((1000.0, 0x180, bytes([1, 0, 0, 0, 0, 0, 0, 0]), False))
        self.page.append_row((1000.0, 0x200, bytes([0xF8, 0x13, 0, 0, 87, 0, 0, 0]), False))

        self.assertEqual(len(self.page.chart.series("200.Soc").points), 1)

    def test_chart_paints_without_error(self):
        self.select(0x180, "NodeState")
        self.page.chart_button.click()
        for i in range(10):
            self.page.append_row((1000.0 + i * 0.1, 0x180,
                                  bytes([1, 0, 0, 0, 0, 0, 0, 0]), False))

        self.assertFalse(self.page.chart.grab().toImage().isNull())


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
@unittest.skipUnless(HAVE_CANTOOLS, "cantools not installed")
class MonitorUplinkTest(unittest.TestCase):
    """MQTT 上行进来的是「窗口内聚合」的一条消息，带聚合帧数 n。"""

    def setUp(self):
        from gui.main_window import MainWindow

        self.app = QApplication.instance() or QApplication([])
        self.window = MainWindow()
        self.window.set_client(UdsClient(ScriptedEcu(ecu_handler)))
        self.page = {p.title: p for p in self.window.pages}["报文监视"]

    def tearDown(self):
        self.page._stop = True
        self.page.stop_source()
        self.page.chart._timer.stop()
        self.window.runner.wait_all(2000)
        self.window.set_client(None)
        self.window.close()

    def test_source_selector_has_mqtt(self):
        items = [self.page.source.itemData(i) for i in range(self.page.source.count())]
        self.assertEqual(items, ["can", "mqtt"])

    def test_aggregated_message_shows_count_and_counts_frames(self):
        self.page.append_row((1000.0, 0x180, bytes([1, 0, 0, 0, 5, 0, 0, 0]), False, 10))

        self.assertEqual(self.page.table.rowCount(), 1)
        self.assertIn("×10", self.page.table.item(0, 2).text())
        # 计数按聚合帧数累加，等价于「总线上出现过多少帧」
        self.assertEqual(self.page.counts[0x180], 10)

    def test_plain_frame_has_no_suffix(self):
        self.page.append_row((1000.0, 0x180, bytes(8), False))
        self.assertEqual(self.page.table.item(0, 2).text(), "NodeStatus")
        self.assertEqual(self.page.counts[0x180], 1)

    def test_stop_source_is_safe_when_not_connected(self):
        self.page.stop_source()          # 不该抛异常
        self.assertIsNone(self.page._uplink)

    def test_aggregated_message_feeds_chart(self):
        # 曲线不区分数据源：MQTT 的聚合消息同样应当进曲线
        self.page.id_filter.setText("")
        self.page.add_series_for(0x200, "PackVoltage")

        self.page.append_row((1000.0, 0x200,
                              bytes([0xF8, 0x13, 0x9C, 0xFF, 87, 65, 0, 0]),
                              False, 25))

        series = self.page.chart.series("200.PackVoltage")
        self.assertIsNotNone(series)
        self.assertEqual(len(series.points), 1)
        self.assertAlmostEqual(series.latest(), 51.12, places=2)


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
@unittest.skipUnless(HAVE_CANTOOLS, "cantools not installed")
class HistoryPageTest(unittest.TestCase):
    """历史页读的是 record 落下的库，与实时页共用同一个文件。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import tempfile
        import time as _t

        from canstudio.history import HistoryStore
        from canstudio.uplink import UplinkFrame
        from gui.main_window import MainWindow

        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = handle.name

        store = HistoryStore(self.db_path)
        base = _t.time() - 60
        for i in range(20):
            store.add(UplinkFrame("vcan1", 0x200,
                                  (5112 + i * 10).to_bytes(2, "little")
                                  + b"\x9C\xFF\x57\x41\x00\x00", count=5),
                      ts=base + i * 2)
        store.add(UplinkFrame("vcan1", 0x180, bytes([1, 0, 0, 0, 7, 0, 0, 0]), count=10),
                  ts=base + 5)
        store.close()

        self.window = MainWindow()
        self.page = {p.title: p for p in self.window.pages}["历史"]
        self.page.db_path.setText(self.db_path)

    def tearDown(self):
        self.page.chart._timer.stop()
        self.window.runner.wait_all(2000)
        self.window.close()
        os.unlink(self.db_path)

    def test_reload_lists_ids(self):
        self.page.reload()

        self.assertEqual(self.page.table.rowCount(), 2)
        self.assertEqual(self.page.table.item(0, 0).text(), "0x180")
        self.assertIn("PackData", self.page.table.item(1, 1).text())
        # 帧数按 n 累加：0x200 二十条 ×5
        self.assertEqual(self.page.table.item(1, 3).text(), "100")

    def test_summary_counts(self):
        self.page.reload()
        self.assertIn("2 个 ID", self.page.summary_label.text())

    def test_selecting_row_plots_series(self):
        self.page.reload()
        self.page.table.selectRow(1)          # 0x200
        self.page.plot_selected()

        series = self.page.chart.series("200.PackVoltage")
        self.assertIsNotNone(series)
        self.assertEqual(len(series.points), 20)
        self.assertAlmostEqual(series.latest(), 53.02, places=2)

    def test_missing_db_is_reported(self):
        self.page.db_path.setText("/nonexistent/gw.db")
        self.page.reload()
        self.assertIn("不存在", self.page.summary_label.text())
