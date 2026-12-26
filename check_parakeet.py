import sys,os,tempfile,json,subprocess
from pathlib import Path
import numpy as np
from unittest.mock import patch
import engine, video, parakeet_local as p
def verify(sample):
    with tempfile.TemporaryDirectory() as td:
        folder=Path(td)
        src=folder/'audio.mka'
        subprocess.run([video.find_ffmpeg(),'-loglevel','error','-stream_loop','-1','-i',str(sample),'-t','38','-c:a','flac',str(src)],check=True)
        job=video.VideoJob(engine.PARAKEET,'','tiny','ru',[str(src)],folder,0)
        job.one(src,0,video.find_ffmpeg())
        words=json.loads(next((folder/'_subtitles').glob('*.json')).read_text(encoding="utf8"))
        assert words and 30 < words[-1]['end'] <= 38.01
        assert all(w['start']<w['end'] for w in words)
        assert all(a['start']<=b['start'] for a,b in zip(words, words[1:]))
        for suffix in ['srt','txt']:
            assert (folder/f'audio.auto.{suffix}').stat().st_size>0
        print('Video OK',len(words))
        pcm=subprocess.check_output([video.find_ffmpeg(),'-loglevel','error','-i',str(sample),'-ac','1','-ar','16000','-f','s16le','-'])
        blocks=np.frombuffer(pcm,dtype='<i2')
        s=engine.Session(engine.PARAKEET,'','','auto',('loop',None),0,folder)
        s.capture=lambda: None
        s.audio=lambda: ((i/16000,blocks[i:i+1600]) for i in range(0,len(blocks),1600))
        with patch.object(s,'cloud') as cloud:
            s.run()
            cloud.assert_not_called()
        assert s.count and not s.cost
        print('Live OK',s.count)
        import desktop as d
        app=d.QApplication.instance() or d.QApplication([])
        cfg=folder/'settings.json'
        cfg.write_text(json.dumps(dict(total=[[1,0],[2,1],[3,2]],rates=[0,5,6],keys=['','',''])))
        with patch.object(d,'config',cfg),patch.object(d,'home',folder),patch.object(engine,'audio_devices',return_value=([],[])):
            w=d.Window()
            assert w.rates==[0,5,6,0] and w.total[-1]==[0,0]
            for i in (1,2,0,3):
                w.provider.setCurrentIndex(i)
                w.vprovider.setCurrentIndex(i)
                assert w.key.isHidden()==(i in (0,3))
                assert w.vlang.isHidden()==(i==3)
                assert w.lang.isHidden()==(i==3)
            w.save()
            w.close()
        print('UI OK')

if __name__=='__main__':
    os.environ['QT_QPA_PLATFORM']='offscreen'
    verify(sys.argv[1] if len(sys.argv)>1 else 'sample.wav')
