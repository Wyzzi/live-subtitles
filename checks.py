from unittest.mock import patch, MagicMock
import engine as e
import tempfile
from pathlib import Path
import numpy as np

def verify(wav):
    from faster_whisper.audio import decode_audio
    from faster_whisper import WhisperModel
    with tempfile.TemporaryDirectory() as td:
        s=e.Session(0,'','tiny','ru',(True,None),0,Path(td))
        import wave
        with wave.open(str(wav)) as f:
            raw=np.frombuffer(f.readframes(f.getnframes()),dtype='<i2')
            samples=np.interp(np.arange(0,len(raw),f.getframerate()/16000),np.arange(len(raw)),raw).astype('<i2')
        samples=np.pad(samples,(3200,16000))
        s.audio=lambda: ((n/16000,samples[n:n+1600]) for n in range(0,len(samples)-1600,1600))
        s.local(WhisperModel('tiny',device='cpu',compute_type='int8',local_files_only=True))
        assert s.count>0
        text=s.path.read_text(encoding='utf-8-sig')
        assert '-->' in text
        print(text)
        count=s.count
        mock=MagicMock()
        def receive():
            import time
            time.sleep(.05)
            yield e.json.dumps(dict(type='Results',is_final=True,start=0,duration=2,channel=dict(alternatives=[dict(transcript='Привет')])))
            yield ''
        mock.recv.side_effect=receive()
        s.engine=1
        s.rate=.0048
        s.sent=0
        with patch.object(e.websocket,'create_connection',return_value=mock):
            s.deepgram()
        assert s.count==count+1 and s.cost>0
        s.sent=0
        s.cost=0
        s.engine=2
        s.rate=.1626
        ch=MagicMock()
        def call(req,**kw):
            items=list(req)
            assert items[0].session_options.recognition_model.audio_format.raw_audio.sample_rate_hertz==16000
            assert len(items[1].chunk.data)==3200
            yield e.stt.StreamingResponse(partial=dict(alternatives=[dict(text='Здрав')]))
            yield e.stt.StreamingResponse(final=dict(alternatives=[dict(text='Здравствуйте',end_time_ms=1300)]))
        ch.__enter__.return_value.stream_stream.return_value=call
        with patch.object(e.grpc,'secure_channel',return_value=ch):
            s.yandex()
        assert s.count==count+2 and s.cost==.1626
        assert 'Здравствуйте' in s.path.read_text(encoding='utf-8-sig')
        s.pending=None
        s.folder=None
        def retry():
            if not s.stop.is_set():
                s.stop.set()
        s.yandex=MagicMock(side_effect=lambda: (_ for _ in ()).throw(OSError()) if s.yandex.call_count==1 else retry())
        s.cloud()
        assert s.yandex.call_count==2
        print('OK')
if __name__=='__main__': verify('sample.wav')
