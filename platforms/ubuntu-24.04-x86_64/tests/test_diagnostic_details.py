import json
import socket
import unittest
import uuid
import tempfile
import threading
from unittest.mock import MagicMock
from pathlib import Path
from unittest.mock import patch

import requests
from xdownloader.core import DownloadError, failure_details, exception_error, network_error, unavailable_error, normalize_url
from xdownloader.account import parse_account_payload
from tests.test_app import TARGET
from tests import test_resolution_errors


class DiagnosticTests(unittest.TestCase):
    def test_logged_in_media_is_kept_despite_sensitive_flags_and_page_notice(self):
        from tests.test_app import page, tweet_obj
        from xdownloader.core import parse_page
        obj = tweet_obj()
        obj['legacy'] = {'possibly_sensitive': True, 'possibly_sensitive_editable': False,
                         'extended_entities': {'media': obj.pop('media_entities2')}}
        obj['mediaVisibilityResults'] = {'reason': 'adult_content'}
        html = 'This post is only available in the X app\nSensitive content\n' + page(obj)
        self.assertEqual(len(parse_page(html, TARGET, authenticated=True).media), 2)

    def test_sensitive_response_without_media_does_not_assert_no_permission(self):
        error = unavailable_error('sensitive')
        self.assertEqual(error.code, 'sensitive')
        self.assertIn('此响应未提供目标媒体', str(error))
        self.assertNotIn('无权', str(error))

    def test_empty_result_names_exact_field_without_guessing_deletion(self):
        with self.assertRaises(DownloadError) as caught:
            parse_account_payload({'data': {'tweetResult': {}}}, TARGET)
        text = failure_details(caught.exception.code, str(caught.exception))
        self.assertIn('data.tweetResult.result 为缺失', text)
        self.assertNotIn('原因未确认', text)
        self.assertNotIn('已删除', text)
        self.assertIn('失败阶段：', text)
        self.assertIn('错误代码：unavailable', text)

    def test_unrecognized_reason_preserves_actual_enum(self):
        error = unavailable_error('BounceDeleted')
        self.assertEqual(error.code, 'unavailable')
        self.assertIn('BounceDeleted', str(error))
        self.assertNotIn('已删除', str(error))

    def test_arbitrary_reason_does_not_expose_credentials(self):
        self.assertNotIn('secret', str(unavailable_error('auth_token=secret https://x.com/?token=secret')))

    def test_capture_and_parser_failure_keep_observed_evidence(self):
        helper = test_resolution_errors.ResolutionErrorTests()
        events = [helper.status(has_main=True), {'type': 'payload', 'status': 200, 'payload': {'data': {}}},
                  {'type': 'capture_error', 'detail': 'JsonException'}]
        with self.assertRaises(DownloadError) as caught:
            helper.run_events(events)
        error = caught.exception
        text = failure_details(error.code, str(error), error.stage, error.evidence)
        self.assertIn('JsonException', text)
        self.assertIn('目标接口响应 1 次', text)
        self.assertIn('HTTP 状态：200', text)
        self.assertIn('检测到目标正文：否', text)

    def test_dns_and_timeout_do_not_log_raw_request_or_proxy_secrets(self):
        error = requests.ConnectionError(socket.gaierror(11001, 'private host secret'))
        result = network_error(error, '媒体传输')
        self.assertEqual(result.code, 'dns')
        self.assertIn('gaierror', result.evidence[0])
        self.assertNotIn('secret', str(result) + str(result.evidence))

    def test_file_errors_are_distinct_and_keep_system_code(self):
        for exc, code in ((OSError(28, 'secret'), 'disk_full'), (PermissionError(13, 'secret'), 'file_permission')):
            result = exception_error(exc, '文件保存')
            text = failure_details(result.code, str(result), result.stage, result.evidence)
            self.assertEqual(result.code, code)
            self.assertIn('errno=', text)
            self.assertNotIn('secret', text)

    def test_internal_error_contains_type_without_exception_values(self):
        error = exception_error(ValueError('auth_token=secret'), '媒体解析')
        text = failure_details(error.code, str(error), error.stage, error.evidence)
        self.assertIn('ValueError', text)
        self.assertNotIn('secret', text)

    def test_formatted_error_not_wrapped_repeatedly(self):
        text = failure_details('timeout', '读取服务器数据超时', '媒体传输')
        self.assertEqual(failure_details('partial', text), text)

    def test_legacy_blank_failure_requests_new_evidence(self):
        for value in ('', '原因未知', '原因未确认', '下载失败'):
            text = failure_details('legacy', value)
            self.assertIn('历史记录未保存', text)
            self.assertNotIn('原因未知', text)

    def test_ffmpeg_exit_preserves_output_and_redacts_remote_parameters(self):
        from xdownloader.conversion import _run_once
        def launch(*args, **kwargs):
            kwargs['stderr'].write(b'Invalid data found when processing input\nauth_token=secret https://example.com/?token=secret')
            process = MagicMock(returncode=9)
            process.poll.return_value = 9
            return process
        with patch('xdownloader.conversion.ffmpeg_path', return_value=Path('ffmpeg')), patch('xdownloader.conversion.subprocess.Popen', side_effect=launch):
            with self.assertRaises(DownloadError) as caught:
                _run_once([], threading.Event(), 5)
        self.assertIn('9', str(caught.exception))
        self.assertIn('Invalid data', caught.exception.evidence[0])
        self.assertNotIn('secret', caught.exception.evidence[0])

    def test_hls_http_403_does_not_claim_login_or_deletion(self):
        from xdownloader.hls import get_bytes
        session = MagicMock()
        session.get.return_value.__enter__.return_value.status_code = 403
        with self.assertRaises(DownloadError) as caught:
            get_bytes('https://video.twimg.com/test.ts', 'direct', '', threading.Event(), 1024, session)
        self.assertEqual(caught.exception.code, 'media_http')
        self.assertIn('403', str(caught.exception))

    def test_hls_segment_failure_reports_position(self):
        from xdownloader.hls import download_hls
        error = DownloadError('media_http', 'HTTP 503')
        with tempfile.TemporaryDirectory() as folder, patch('xdownloader.hls.media_playlist', return_value=(['https://video.twimg.com/one.ts'], 2)), patch('xdownloader.hls.get_bytes', side_effect=error):
            with self.assertRaises(DownloadError) as caught:
                download_hls('', Path(folder)/'test.part', 'direct', '', threading.Event(), lambda *args: None)
        self.assertEqual(caught.exception.stage, '回放分段下载')
        self.assertIn('1/1', caught.exception.evidence[0])

    def test_hls_merge_keeps_ffmpeg_diagnostic(self):
        from xdownloader.hls import download_hls
        error = DownloadError('conversion_failed', 'FFmpeg 文件处理失败（退出码 1）').with_context(evidence='Invalid data found')
        with tempfile.TemporaryDirectory() as folder, patch('xdownloader.hls.media_playlist', return_value=(['https://video.twimg.com/one.ts'], 2)), patch('xdownloader.hls.get_bytes', return_value=(b'test', '')), patch('xdownloader.hls._run', side_effect=error):
            with self.assertRaises(DownloadError) as caught:
                download_hls('', Path(folder)/'test.part', 'direct', '', threading.Event(), lambda *args: None)
        self.assertEqual(caught.exception.code, 'hls_mux')
        self.assertEqual(caught.exception.stage, '回放文件合并')
        self.assertIn('Invalid data found', caught.exception.evidence)


class DetailUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from xdownloader.storage import Store
        from xdownloader.ui import MainWindow
        folder = Path(__file__).resolve().parents[1]/'work/diagnostic-ui'/uuid.uuid4().hex
        self.window = MainWindow(Store(folder), interactive_close=False)
        self.window.timer.stop()

    def tearDown(self):
        self.window.close()
        self.app.processEvents()

    def test_selected_details_refresh_when_failure_changes(self):
        w = self.window
        ids, _ = w.store.add_urls([TARGET], gif_mode='mp4')
        with patch.object(w.engine, 'enqueue'):
            w.tick()
            item = w.active.topLevelItem(0).child(0)
            item.setSelected(True)
            w.show_details(w.active)
            w.store.update_tweet(ids[0], status='failed', error_code='unavailable', error='data.tweetResult.result 为null')
            w.tick()
            self.assertIn('data.tweetResult.result 为null', w.detail.toPlainText())
            w.store.update_tweet(ids[0], error_code='timeout', error='读取服务器数据超时')
            w.tick()
            self.assertIn('读取服务器数据超时', w.detail.toPlainText())
            self.assertNotIn('为null', w.detail.toPlainText())
            cursor = w.detail.textCursor()
            cursor.setPosition(0)
            cursor.setPosition(4, cursor.MoveMode.KeepAnchor)
            w.detail.setTextCursor(cursor)
            w.tick()
            self.assertTrue(w.detail.textCursor().hasSelection())

    def test_refresh_without_selection_preserves_input_or_network_message(self):
        w = self.window
        w.detail.setPlainText('输入链接格式错误，请检查第 2 行')
        w.store.add_urls([TARGET], gif_mode='mp4')
        with patch.object(w.engine, 'enqueue'):
            w.tick()
        self.assertEqual(w.detail.toPlainText(), '输入链接格式错误，请检查第 2 行')

    def test_parent_and_report_include_every_failed_file(self):
        from tests.test_ui_groups import row
        from xdownloader.ui import tweet_failure_details, DownloadReport
        item = row('123456789', status='failed')
        item.update(error_code='partial', error='第一个文件失败')
        item['media'][0]['error'] = '读取服务器数据超时'
        item['media'].append(dict(item['media'][0], filename='second.mp4', media_id='second', seq=2, error='磁盘空间不足'))
        text = tweet_failure_details(item)
        self.assertIn('读取服务器数据超时', text)
        self.assertIn('磁盘空间不足', text)
        dialog = DownloadReport([item])
        self.assertIn('second.mp4', dialog.tables['失败'].item(0, 3).text())
        dialog.close()


if __name__ == '__main__':
    unittest.main()
