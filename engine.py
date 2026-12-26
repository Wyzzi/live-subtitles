import time, queue, threading, json, math, sys
from pathlib import Path
import numpy as np
from audio_core import SpeechSegmenter
import parakeet_local as parakeet

PARAKEET = 3
CLOUD = (1, 2)
import certifi, grpc, websocket, stt_pb2 as stt

# NOTE: soundcard initialises COM as MTA on the thread that imports it, which
# breaks Qt's OLE (native dialogs, drag & drop) if that happens on the main
# thread. So it is imported lazily from worker threads, and every later thread
# that touches it has to join the MTA first.
def _soundcard():
    import ctypes
    import sys
    if "soundcard" not in sys.modules:
        import soundcard as sc
    else:
        ctypes.OleDLL("ole32").CoInitializeEx(None, 0)
        import soundcard as sc
    return sc


def audio_devices():
    """[(id, name)] for output loopback and microphones.

    The properties are read here, inside the worker thread, because soundcard's
    device objects are COM objects bound to the thread that created them.
    """
    sc = _soundcard()
    return ([(d.id, d.name) for d in sc.all_speakers()],
            [(d.id, d.name) for d in sc.all_microphones()])

class SetupError(Exception):
    pass

def stamp(t):
    m, ms = divmod(round(t*1000), 1000)
    h, m = divmod(m, 3600)
    return f"{h:02}:{m//60:02}:{m%60:02},{ms:03}"

class Session:
    def __init__(self, engine, key, model, lang, source, rate, folder):
        self.engine, self.key, self.model, self.lang = engine, key, model, lang
        self.source, self.rate, self.folder = source, rate, folder
        self.events = queue.Queue()
        self.blocks = queue.Queue(60)
        self.stop = threading.Event()
        self.count = self.end = self.frames = self.cost = 0
        self.pending = None
        self.path = None

    def status(self, text):
        self.events.put(('status',text))

    def result(self, text, final, start, end):
        text = ' '.join(text.split())
        if not text:
            return
        self.pending = None if final else (text, True, start, end)
        self.events.put(('caption',text,final))
        if final and self.folder:
            start = max(start,self.end)
            self.end = max(start+.2,end)
            self.count += 1
            try:
                if not self.path:
                    from datetime import datetime
                    self.folder.mkdir(exist_ok=True,parents=True)
                    self.path = self.folder / datetime.now().strftime('%Y-%m-%d_%H-%M-%S_%f.srt')
                with self.path.open('a',encoding='utf-8-sig') as f:
                    f.write(f'{self.count}\n{stamp(start)} --> {stamp(self.end)}\n{text}\n\n')
            except OSError as err:
                raise SetupError(f'Ошибка записи SRT — {err}') from err

    def capture(self):
        sc = _soundcard()
        kind, value = self.source
        if kind == 'app':
            self.capture_app(value)
            return
        try:
            loop = kind == 'loop'
            device = value
            if not device:
                device = (sc.default_speaker() if loop else sc.default_microphone()).id
            mic = sc.get_microphone(device, include_loopback=loop)
            with mic.recorder(samplerate=48000) as rec:
                self.origin = time.monotonic()
                while not self.stop.is_set():
                    x = rec.record(numframes=4800).mean(axis=1).reshape(-1,3).mean(axis=1)
                    data = (np.clip(x,-1,1)*32767).astype('<i2')
                    if self.blocks.full():
                        try: self.blocks.get_nowait()
                        except queue.Empty: pass
                    self.blocks.put((max(0,time.monotonic()-self.origin-.1),data))
        except Exception as e:
            self.stop.set()
            self.status(f'Ошибка аудиоустройства — {e}')

    def capture_app(self, pid):
        from appaudio import ProcessLoopback
        self.origin = time.monotonic()

        def push(pcm):
            if self.blocks.full():
                try: self.blocks.get_nowait()
                except queue.Empty: pass
            self.blocks.put((max(0,time.monotonic()-self.origin-.1),pcm))

        def fail(err):
            self.stop.set()
            self.status(f'Ошибка захвата программы — {err}')

        cap = ProcessLoopback(pid, on_block=push, on_error=fail)
        try:
            cap.start()
            while not self.stop.is_set():
                self.stop.wait(.2)
        except Exception as e:
            self.stop.set()
            self.status(f'Ошибка захвата программы — {e}')
        finally:
            cap.stop()

    def audio(self):
        while not self.stop.is_set():
            try: yield self.blocks.get(timeout=.15)
            except queue.Empty: continue

    def local(self, model):
        vad = SpeechSegmenter(.004,400,3.8)
        def decode(x, start):
            if x is None or len(x)<3200: return
            if self.engine == PARAKEET:
                result = parakeet.recognize(model, x)
                self.result(result.text, True, start, start + len(x) / 16000)
                return
            segments,_ = model.transcribe(x.astype('float32')/32768, language=self.lang,
                beam_size=1, condition_on_previous_text=False, vad_filter=True,
                vad_parameters=dict(min_silence_duration_ms=300))
            for s in segments:
                self.result(s.text,True,start+s.start,start+s.end)
        start = 0
        for t,x in self.audio():
            self.frames += 1
            if not vad.speaking: start=t
            decode(vad.push(x),start)
        decode(vad._flush(),start)

    def charge(self):
        self.sent += 1
        self.frames += 1
        if self.engine==1: self.cost += self.rate/600
        elif self.sent%150==1: self.cost += self.rate

    def deepgram(self):
        url = ('wss://api.deepgram.com/v1/listen?model=nova-3&encoding=linear16'
               '&sample_rate=16000&channels=1&interim_results=true&smart_format=true'
               '&endpointing=400&language='+self.lang)
        ws = websocket.create_connection(url,header={'Authorization':'Token '+self.key},
                    sslopt={'ca_certs':certifi.where()},timeout=8,redirect_limit=0)
        done = threading.Event()
        fault = []
        def send():
            try:
                for t,x in self.audio():
                    if done.is_set(): return
                    if not self.sent: self.offset=t
                    ws.send_binary(x.tobytes())
                    self.charge()
                ws.send('{"type":"CloseStream"}')
            except Exception as e:
                fault.append(e)
                ws.abort()
        thread = threading.Thread(target=send,daemon=True)
        thread.start()
        self.status('Deepgram подключён')
        try:
            while not fault:
                msg = ws.recv()
                if not msg: break
                d = json.loads(msg)
                if d.get('type')=='Error': raise SetupError('Deepgram — '+d.get('description','Ошибка API'))
                if d.get('type')!='Results': continue
                a = d['channel']['alternatives'][0]
                words = a.get('words') or [{}]
                self.result(a['transcript'],d['is_final'],self.offset+words[0].get('start',d['start']),
                            self.offset+words[-1].get('end',d['start']+d['duration']))
            if fault: raise fault[0]
        finally:
            done.set()
            ws.shutdown()
            thread.join(1)

    def yandex(self):
        def requests():
            yield options(self.lang)
            for t,x in self.audio():
                if not self.sent: self.offset=t
                self.charge()
                yield stt.StreamingRequest(chunk={'data':x.tobytes()})
                if self.sent>=2850: return
        creds = grpc.ssl_channel_credentials(Path(certifi.where()).read_bytes())
        with grpc.secure_channel('stt.api.cloud.yandex.net:443',creds,
                options=[('grpc.keepalive_time_ms',10000),('grpc.keepalive_timeout_ms',5000)]) as ch:
            call = ch.stream_stream('/speechkit.stt.v3.Recognizer/RecognizeStreaming',
                request_serializer=stt.StreamingRequest.SerializeToString,
                response_deserializer=stt.StreamingResponse.FromString)
            responses = call(requests(),timeout=305,metadata=(('authorization','Api-Key '+self.key),))
            for r in responses:
                final = r.HasField('final')
                alts = (r.final if final else r.partial).alternatives
                if alts:
                    a = alts[0]
                    self.result(a.text, final,self.offset+a.start_time_ms/1000,
                                self.offset+(a.end_time_ms or self.sent*100)/1000)

    def cloud(self):
        delay=1
        while not self.stop.is_set():
            self.sent=0
            self.offset=0
            self.status('Подключение…' if self.engine==1 else 'Яндекс · потоковое распознавание')
            try:
                (self.deepgram if self.engine==1 else self.yandex)()
                if self.engine==2 and self.sent>=2850: continue
            except grpc.RpcError as e:
                if e.code() in (grpc.StatusCode.PERMISSION_DENIED,grpc.StatusCode.UNAUTHENTICATED,
                        grpc.StatusCode.INVALID_ARGUMENT,grpc.StatusCode.RESOURCE_EXHAUSTED):
                    raise SetupError(f'Яндекс — {e.code().name}. Проверьте ключ, права и квоту.')
            except websocket.WebSocketBadStatusException as e:
                if 400<=e.status_code<500:
                    raise SetupError(f'Deepgram — HTTP {e.status_code}. Проверьте ключ и баланс.')
            except (OSError,websocket.WebSocketException): pass
            finally:
                if self.pending: self.result(*self.pending)
            if self.sent>100: delay=1
            if not self.stop.is_set():
                self.status(f'Связь прервана · повтор через {delay} с')
                self.stop.wait(delay)
                delay=min(30,delay*2)
                while self.blocks.qsize()>4: self.blocks.get_nowait()

    def run(self):
        try:
            if self.engine == PARAKEET:
                self.status(parakeet.LOADING)
                model = parakeet.load()
            elif not self.engine:
                self.status('Загрузка Whisper… При первом запуске нужна сеть.')
                from faster_whisper import WhisperModel
                try: model=WhisperModel(self.model, device='cpu', compute_type='int8',local_files_only=True)
                except (OSError,ValueError): model=WhisperModel(self.model,device='cpu',compute_type='int8')
            if self.stop.is_set(): return
            self.status('Слушаю звук')
            threading.Thread(target=self.capture,daemon=True).start()
            if self.engine in CLOUD: self.cloud()
            else: self.local(model)
        except Exception as e:
            msg=str(e)
            if self.key: msg=msg.replace(self.key,'***')
            self.status('Ошибка · '+msg[:240])
        finally:
            self.stop.set()
            self.events.put(('end',))

def options(lang):
    return stt.StreamingRequest(session_options={'recognition_model':dict(model='general',
        audio_format={'raw_audio':dict(audio_encoding=1,sample_rate_hertz=16000,audio_channel_count=1)},
        language_restriction=dict(restriction_type=1,language_code=[{'ru':'ru-RU','en':'en-US'}[lang]]),
        audio_processing_type=1)})
