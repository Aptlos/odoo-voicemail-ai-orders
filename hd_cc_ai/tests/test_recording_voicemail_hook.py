from unittest.mock import patch

from odoo.tests import tagged

from .common import HdCcAiCommon


@tagged('post_install', '-at_install')
class TestUploadVoicemailHook(HdCcAiCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = cls.env['asterisk_plus.server'].create({
            'name': 'AI Test Server',
            'user': cls.env.user.id,
        })
        cls.call = cls.env['asterisk_plus.call'].create({
            'calling_number': '+380501111111',
            'called_number': '0800300000',
        })
        cls.channel = cls.env['asterisk_plus.channel'].create({
            'server': cls.server.id,
            'channel': 'PJSIP/test-0001',
            'call': cls.call.id,
        })
        cls.settings = cls.env['asterisk_plus.settings']

    def _upload(self):
        return self.env['asterisk_plus.recording'].upload_voicemail(
            {'file_name': 'vm-test.wav', 'file_data': 'ZmFrZQ=='},
            channel_id=self.channel.id,
        )

    def test_call_fields_always_written(self):
        """super() must run regardless of AI settings — existing voicemail
        widget on the call form must keep working unchanged.
        """
        self.settings.set_param('ai_auto_order_from_voicemail', False)
        self._upload()
        self.assertEqual(self.call.voicemail_filename, 'vm-test.wav')

    def test_no_recording_created_when_ai_disabled(self):
        self.settings.set_param('ai_auto_order_from_voicemail', False)
        self.settings.set_param('transcript_calls', True)
        self._upload()
        recording = self.env['asterisk_plus.recording'].search([('call', '=', self.call.id)])
        self.assertFalse(recording)

    def test_no_recording_created_when_transcript_calls_disabled(self):
        self.settings.set_param('ai_auto_order_from_voicemail', True)
        self.settings.set_param('transcript_calls', False)
        self._upload()
        recording = self.env['asterisk_plus.recording'].search([('call', '=', self.call.id)])
        self.assertFalse(recording)

    def test_recording_created_when_both_settings_enabled(self):
        self.settings.set_param('ai_auto_order_from_voicemail', True)
        self.settings.set_param('transcript_calls', True)
        with patch('threading.Thread.start'):
            self._upload()
        recording = self.env['asterisk_plus.recording'].search([('call', '=', self.call.id)])
        self.assertTrue(recording)
        self.assertTrue(recording.is_voicemail)
