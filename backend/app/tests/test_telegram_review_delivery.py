import asyncio
import json
import sqlite3
from types import SimpleNamespace

from app.services.interaction_channels import OutboundMessage, SendResult
from app.services.telegram_adapter import TelegramChannelAdapter
from app.services import choice_channel


def test_review_buttons_follow_successful_attachment_delivery(monkeypatch):
    adapter = TelegramChannelAdapter()
    calls = []
    async def send_text(*args, **kwargs):
        calls.append('buttons')
        return {'message_id': 42}
    async def send_media(**kwargs):
        calls.append('attachment')
        return SendResult(ok=True)
    monkeypatch.setattr(adapter, '_limiter_allows', lambda _: True)
    monkeypatch.setattr(adapter, 'client_for', lambda _: SimpleNamespace(send_message=send_text))
    monkeypatch.setattr(adapter, 'send_media', send_media)
    message = OutboundMessage(text='Review', media_refs=({'url': 'https://example.test/scoped'},),
                              buttons=(('Approve', 'approve'),))
    result = asyncio.run(adapter.send_message(connection={}, chat_ref='test', message=message))
    assert result.ok and calls == ['attachment', 'buttons']
    calls.clear()
    async def fail_media(**kwargs):
        calls.append('failed attachment')
        return SendResult(ok=False, detail='unavailable')
    monkeypatch.setattr(adapter, 'send_media', fail_media)
    result = asyncio.run(adapter.send_message(connection={}, chat_ref='test', message=message))
    assert not result.ok and calls == ['failed attachment']


def test_choice_keeps_scoped_attachment_url(tmp_path, monkeypatch):
    def connect():
        db = sqlite3.connect(tmp_path / 'choices.sqlite')
        db.row_factory = sqlite3.Row
        db.executescript(choice_channel._SCHEMA_SQL)
        return db
    async def no_send(session_id):
        return {'status': 'sending'}
    monkeypatch.setattr(choice_channel, '_db', connect)
    monkeypatch.setattr(choice_channel, 'send_session', no_send)
    result = choice_channel.request_choice(tenant_id='tenant', project_id='project', set_key='review',
        title='Review', text='Review evidence', options=[{'key': True, 'label': 'Approve'}],
        submit={'contract': 'line', 'operation': 'review'}, background=False,
        media_refs=[{'media_id': 'media', 'url': 'https://example.test/scoped'}])
    with connect() as db:
        row = db.execute('SELECT submit_json FROM choice_sessions WHERE id=?', (result['session_id'],)).fetchone()
    assert json.loads(row['submit_json'])['_media_refs'][0]['url'] == 'https://example.test/scoped'


def test_review_audio_and_json_are_uploaded_because_telegram_only_fetches_pdf_zip_gif(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from app.services import telegram_adapter as module

    sent = []

    async def send_audio_file(chat, path, filename, caption=''):
        sent.append(('audio', filename, open(path, 'rb').read()))
        return {'message_id': 1}

    async def send_document_file(chat, path, filename, caption=''):
        sent.append(('upload', filename, open(path, 'rb').read()))
        return {'message_id': 2}

    async def send_document(chat, url, caption=''):
        sent.append(('url', url, b''))
        return {'message_id': 3}

    source = tmp_path / 'body'
    source.write_bytes(b'RIFF-audio')

    @contextmanager
    def stream(self, url, *, max_bytes, timeout_seconds=20.0, internal_endpoint_ref='', headers=None):
        yield {'path': source, 'status_code': 200}

    adapter = TelegramChannelAdapter()
    monkeypatch.setattr(adapter, 'client_for', lambda _: SimpleNamespace(
        send_audio_file=send_audio_file, send_document_file=send_document_file, send_document=send_document))
    monkeypatch.setattr(module.HTTPService, 'stream_to_temp_file', stream)
    monkeypatch.setattr(module.HTTPService, 'validate_public_url', lambda self, url: {})

    def send(name, content_type):
        ref = {'url': 'https://media.example.test/l/token', 'name': name, 'content_type': content_type}
        return asyncio.run(adapter.send_media(connection={}, chat_ref='c', media_ref=ref))

    assert send('output.wav', 'audio/x-wav').ok
    assert send('narration.mp3', 'audio/mpeg').ok
    assert send('manifest.json', 'application/json').ok
    assert send('report.pdf', 'application/pdf').ok
    assert [(kind, name) for kind, name, _ in sent] == [
        ('upload', 'output.wav'), ('audio', 'narration.mp3'), ('upload', 'manifest.json'),
        ('url', 'https://media.example.test/l/token')]
    assert sent[0][2] == b'RIFF-audio'
