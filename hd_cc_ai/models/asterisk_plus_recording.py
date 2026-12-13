import json
import logging

from odoo import api, fields, models

logger = logging.getLogger(__name__)


class Recording(models.Model):
    _inherit = 'asterisk_plus.recording'

    is_voicemail = fields.Boolean(readonly=True, index=True)
    asr_words = fields.Text(
        readonly=True,
        help='Words as AWS Transcribe heard them, in spoken order, with its confidence for each: '
             'JSON [[word, confidence], ...]. asterisk_plus keeps only the text; this keeps the doubt.')

    def _download_transcription_from_s3(self):
        data = super()._download_transcription_from_s3()
        try:
            words = [
                [item['alternatives'][0]['content'], float(item['alternatives'][0]['confidence'])]
                for item in data['results']['items'] if item.get('type') == 'pronunciation'
            ]
            self.asr_words = json.dumps(words, ensure_ascii=False)
        except (KeyError, IndexError, TypeError, ValueError):
            logger.warning('No word confidences in the transcription of recording %s.', self.id)
        return data

    @api.model
    def upload_voicemail(self, data, channel_id=None, file_path=None):
        result = super().upload_voicemail(data, channel_id=channel_id, file_path=file_path)
        if not result:
            return result

        settings = self.env['asterisk_plus.settings'].sudo()
        if not (settings.get_param('ai_auto_order_from_voicemail')
                and settings.get_param('transcript_calls')):
            return result

        channel = self.env['asterisk_plus.channel'].browse(channel_id)
        if not channel or not channel.call:
            logger.warning('AI voicemail draft: no call found for channel %s.', channel_id)
            return result

        vals = {
            'call': channel.call.id,
            'recording_filename': data.get('file_name'),
            'is_voicemail': True,
        }
        if settings.get_param('recording_storage') == 'filestore':
            vals['recording_attachment'] = data.get('file_data')
        else:
            vals['recording_data'] = data.get('file_data')

        self.sudo().create(vals)
        return result

    def _get_transcript_in_thread(self):
        super()._get_transcript_in_thread()
        with self.pool.cursor() as new_cr:
            self_new = self.with_env(self.env(cr=new_cr))
            if self_new.is_voicemail and self_new.aws_transcription_job_status == 'completed':
                try:
                    self_new.env['hd.cc.ai.order.draft'].sudo().create_from_recording(self_new)
                    new_cr.commit()
                except Exception:
                    logger.exception('AI order draft creation failed for recording %s', self_new.id)
