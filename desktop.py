import os, sys, ctypes, ctypes.wintypes as wt, threading, time, json, queue
from pathlib import Path
if sys.stdout is None: sys.stdout=open(os.devnull,'w')
if sys.stderr is None: sys.stderr=open(os.devnull,'w')
os.environ['HF_HUB_DISABLE_XET']='1'
os.environ['HF_HUB_DISABLE_PROGRESS_BARS']='1'
import win32crypt
from PySide6.QtCore import Qt, QTimer, QStandardPaths, QRectF, QUrl
from PySide6.QtGui import (QColor,QIcon,QPainter,QPainterPath,QPen,QFont,
                            QFontMetrics,QDesktopServices,QLinearGradient)
from PySide6.QtWidgets import (QApplication,QWidget,QLabel,QPushButton,QLineEdit,
    QComboBox,QSpinBox,QDoubleSpinBox,QCheckBox,QTabWidget,QHBoxLayout,QVBoxLayout,QFormLayout,
    QListWidget,QListWidgetItem,QProgressBar,QPlainTextEdit,QFileDialog,QAbstractItemView)
from engine import Session
from video import VideoJob, VIDEO_EXT, probe_tracks, track_label, find_ffmpeg
import appaudio
import engine as eng

home=Path(os.environ['LOCALAPPDATA'])/'LiveSubtitles'
config=home/'settings.json'
folder=Path(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation))/'Live Subtitles'
providers=['Whisper  ·  на компьютере','Deepgram  ·  Nova-3','Яндекс  ·  SpeechKit','Parakeet  ·  v3 CPU, язык авто']
user=ctypes.windll.user32

class Captions(QWidget):
    def __init__(self,parent,preview=False):
        super().__init__(parent if preview else None)
        self.ui=parent
        self.preview=preview
        self.words=''
        if preview:
            self.setMinimumHeight(116)
        else:
            self.setWindowFlags(Qt.Tool|Qt.FramelessWindowHint|Qt.WindowStaysOnTopHint|Qt.WindowDoesNotAcceptFocus)
            self.setAttribute(Qt.WA_TranslucentBackground)
            self.setAttribute(Qt.WA_ShowWithoutActivating)
            self.setAttribute(Qt.WA_TransparentForMouseEvents)
            self.setWindowFlag(Qt.WindowTransparentForInput)
    def place(self):
        r=self.ui.screen().geometry()
        w=int(r.width()*.88)
        h=(QFontMetrics(self.fontForText()).height()+5)*self.ui.lines.value()+22
        y=int((r.height()-h)*self.ui.position.value()/100)
        self.setGeometry(r.left()+(r.width()-w)//2,r.top()+y,w,h)
        self.update()
    def fontForText(self):
        f=QFont('Segoe UI')
        f.setBold(True)
        size=self.ui.sizebox.value()
        f.setPixelSize(min(30,round(size*.62)) if self.preview else size)
        return f
    def paintEvent(self,event):
        p=QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if self.preview:
            grad=QLinearGradient(0,0,self.width(),self.height())
            grad.setColorAt(0,QColor('#365771'))
            grad.setColorAt(1,QColor('#20766f'))
            p.setPen(Qt.NoPen)
            p.setBrush(grad)
            p.drawRoundedRect(self.rect(),12,12)
        f=self.fontForText()
        fm=QFontMetrics(f)
        rows=[]
        width=self.width()-40
        for word in self.words.split():
            if rows and fm.horizontalAdvance(rows[-1]+' '+word)<=width:
                rows[-1]+=' '+word
            else:
                rows.append(word)
        rows=rows[-self.ui.lines.value():]
        step=fm.height()+5
        h=len(rows)*step+14
        y=(self.height()-h)//2 if self.preview else self.height()-h
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0,0,0,round(self.ui.alpha.value()*2.55)))
        p.drawRoundedRect(QRectF(0,y,self.width(),h),10,10)
        path=QPainterPath()
        for i,row in enumerate(rows):
            row=fm.elidedText(row,Qt.ElideRight,width)
            path.addText((self.width()-fm.horizontalAdvance(row))/2,y+9+i*step+fm.ascent(),f,row)
        p.strokePath(path,QPen(QColor('black'),max(3,f.pixelSize()*.13),Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin))
        p.fillPath(path,QColor('#ffe35b' if self.ui.color.currentIndex() else 'white'))
        p.end()

def combo(items):
    w=QComboBox()
    w.addItems(items)
    return w

def spin(lo,hi,n,suffix=''):
    w=QSpinBox()
    w.setRange(lo,hi)
    w.setValue(n)
    w.setSuffix(suffix)
    return w

class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Live Subtitles')
        self.setMinimumWidth(570)
        self.setWindowIcon(QIcon(str(Path(__file__).with_name('live.ico'))))
        self.job=None
        self.hot=False
        self.last=0
        self.history=''
        self.keys=['']*len(providers)
        self.rates=[0,.0048,.1626,0]
        self.total=[[0,0] for _ in providers]
        try:
            cfg=json.loads(config.read_text(encoding='utf8'))
        except (OSError,ValueError): cfg={}
        for i, row in enumerate(cfg.get('total',[])[:len(providers)]):
            self.total[i]=row
        for i in eng.CLOUD:
            if i < len(cfg.get('rates',[])):
                self.rates[i]=cfg['rates'][i]
        for i,c in enumerate(cfg.get('keys',[])):
            if c and i in eng.CLOUD:
                try: self.keys[i]=win32crypt.CryptUnprotectData(bytes.fromhex(c),None,None,None,1)[1].decode()
                except Exception: pass
        box=QVBoxLayout(self)
        box.setContentsMargins(23,18,23,20)
        box.setSpacing(12)
        title=QLabel('Live Subtitles')
        title.setStyleSheet('font-size:26px;font-weight:700')
        head=QHBoxLayout()
        head.addWidget(title)
        head.addStretch()
        self.test=QPushButton('Показать пример')
        self.test.clicked.connect(self.example)
        head.addWidget(self.test)
        box.addLayout(head)
        self.preview=Captions(self,True)
        self.preview.words='Мы успели на последний поезд.'
        self.overlay=Captions(self)
        box.addWidget(self.preview)
        tabs=QTabWidget()
        self.tabs=tabs
        box.addWidget(tabs)
        def page(title):
            w=QWidget()
            tabs.addTab(w,title)
            form=QFormLayout(w)
            form.setContentsMargins(15,15,15,15)
            form.setSpacing(10)
            form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            return w,form
        self.setup,a=page('Распознавание')
        self.form=a
        self.provider=combo(providers)
        self.source=combo([])
        self.devices=[('loop',None),('mic',None)]
        self.source.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.source.setMinimumContentsLength(22)
        self.rescan=QPushButton('⟳')
        self.rescan.setFixedWidth(38)
        self.rescan.setToolTip('Обновить список устройств и программ')
        self.rescan.clicked.connect(lambda: self.fill_sources())
        srcrow=QHBoxLayout()
        srcrow.addWidget(self.source,1)
        srcrow.addWidget(self.rescan)
        self.lang=combo(['Русский','Английский'])
        self.model=combo(['tiny','base','small','medium','large-v3-turbo'])
        self.key=QLineEdit()
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText('Вставьте ключ сервиса')
        self.key.setClearButtonEnabled(True)
        self.rate=QDoubleSpinBox()
        self.rate.setDecimals(6)
        self.rate.setRange(0,999)
        self.rate.setSingleStep(.0001)
        for label,w in [('Движок',self.provider),('Язык речи',self.lang),
                        ('Модель CPU',self.model),('API-ключ',self.key),('Тариф',self.rate)]:
            a.addRow(label,w)
        a.insertRow(1,'Источник',srcrow)
        self.tip=QLabel()
        self.tip.setWordWrap(True)
        self.tip.setOpenExternalLinks(True)
        a.addRow(self.tip)
        _,b=page('Вид субтитров')
        self.sizebox=spin(18,76,38,' пикс.')
        self.alpha=spin(0,100,65,' %')
        self.position=spin(0,100,92,' %')
        self.lines=spin(2,3,2)
        self.color=combo(['Белый','Жёлтый'])
        for label,w in [('Цвет с обводкой',self.color),('Размер букв',self.sizebox),
                ('Непрозрачность фона',self.alpha),('От верха экрана',self.position),('Строки',self.lines)]:
            b.addRow(label,w)
        _,c=page('Записи и расходы')
        self.srt=QCheckBox('Сохранять каждый сеанс в SRT')
        c.addRow(self.srt)
        link=QPushButton('Открыть папку с записями')
        link.clicked.connect(self.openFolder)
        c.addRow(link)
        self.stats=QLabel()
        c.addRow(self.stats)
        note=QLabel('Оценка по объёму аудио и тарифу на момент сеанса. Льготы, остаток баланса и комиссии не учитываются.')
        note.setWordWrap(True)
        c.addRow(note)

        self.video_page,v=page('Видео')
        v.setSpacing(7)
        self.vfiles=QListWidget()
        self.vfiles.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.vfiles.setMinimumHeight(90)
        self.vfiles.setMaximumHeight(120)
        self.vfiles.setStyleSheet("QListWidget{background:#0e1621;border:1px solid #304055;"
                                  "border-radius:8px;padding:5px}")
        self.vfiles.setToolTip('Перетащите сюда видеофайлы или папку')
        self.vlog=QPlainTextEdit()
        self.vlog.setReadOnly(True)
        self.vlog.setMaximumBlockCount(500)
        self.vlog.setStyleSheet("QPlainTextEdit{background:#0e1621;border:1px solid #304055;"
                                "border-radius:8px;font-family:Consolas;font-size:12px}")
        vlist=QHBoxLayout()
        vlist.addWidget(self.vfiles,3)
        vlist.addWidget(self.vlog,2)
        v.addRow(vlist)
        self.vadd=QPushButton('Добавить видео')
        self.vadd.clicked.connect(self.pick_videos)
        self.vremove=QPushButton('Убрать')
        self.vremove.clicked.connect(self.remove_videos)
        self.vclear=QPushButton('Очистить')
        self.vclear.clicked.connect(self.vfiles.clear)
        vrow=QHBoxLayout()
        for w in (self.vadd,self.vremove,self.vclear):
            vrow.addWidget(w)
        vrow.addStretch()
        v.addRow(vrow)
        self.vprovider=combo(providers)
        self.vprovider.currentIndexChanged.connect(self.vswitch)
        self.vmodel=combo(['tiny','base','small','medium','large-v3-turbo'])
        self.vmodel.setCurrentIndex(2)
        self.vmodel.setToolTip('Чем больше модель, тем точнее и тем медленнее')
        self.vlang=combo(['Русский','Английский'])
        self.vtrack=combo([])
        self.vtrack.addItem('Авто (первая дорожка)', None)
        self.vtrack.setToolTip('Какая звуковая дорожка файла идёт в распознавание '
                               '(список строится по первому файлу)')
        self.vsame=QCheckBox('Рядом с видео')
        self.vsame.setChecked(True)
        self.vtxt=QCheckBox('Текст .txt')
        self.vtxt.setChecked(True)
        self.vdir=QLineEdit()
        self.vdir.setPlaceholderText('папка для SRT')
        self.vdir.setEnabled(False)
        self.vbrowse=QPushButton('…')
        self.vbrowse.setFixedWidth(40)
        self.vbrowse.clicked.connect(self.pick_vdir)
        self.vsame.toggled.connect(lambda on:(self.vdir.setEnabled(not on),self.vbrowse.setEnabled(not on)))
        vdirrow=QHBoxLayout()
        vdirrow.addWidget(self.vdir,1)
        vdirrow.addWidget(self.vbrowse)
        v.addRow('Движок',self.vprovider)
        v.addRow('Модель Whisper',self.vmodel)
        v.addRow('Язык речи',self.vlang)
        v.addRow('Звуковая дорожка',self.vtrack)
        vflags=QHBoxLayout()
        vflags.addWidget(self.vsame)
        vflags.addWidget(self.vtxt)
        vflags.addStretch()
        v.addRow('Куда сохранять',vflags)
        v.addRow('',vdirrow)
        self.vstart=QPushButton('Сделать субтитры')
        self.vstart.setObjectName('primary')
        self.vstart.clicked.connect(self.vtoggle)
        self.vcancel=QPushButton('Остановить')
        self.vcancel.setEnabled(False)
        self.vcancel.clicked.connect(self.vstop)
        vrun=QHBoxLayout()
        vrun.addWidget(self.vstart,1)
        vrun.addWidget(self.vcancel)
        v.addRow(vrun)
        self.vbar=QProgressBar()
        self.vbar.setRange(0,100)
        self.vbar.setValue(0)
        self.vbar.setTextVisible(False)
        self.vbar.setFixedHeight(10)
        v.addRow(self.vbar)
        self.vstatus=QLabel('Готово к работе')
        self.vstatus.setWordWrap(True)
        self.vstatus.setStyleSheet('color:#74e0c3')
        v.addRow(self.vstatus)
        self.vjob=None
        self.status=QLabel('Готово к запуску')
        self.status.setWordWrap(True)
        self.status.setStyleSheet('color:#74e0c3')
        box.addWidget(self.status)
        self.meter=QLabel()
        box.addWidget(self.meter)
        self.start=QPushButton()
        self.start.setObjectName('primary')
        self.start.clicked.connect(self.toggle)
        box.addWidget(self.start)
        self.fields={'model':self.model,'lang':self.lang,'color':self.color,'size':self.sizebox,
                     'lines':self.lines,'alpha':self.alpha,'position':self.position}
        for name,w in self.fields.items():
            if isinstance(w,QComboBox):
                w.setCurrentIndex(cfg.get(name,0))
                w.currentIndexChanged.connect(self.refresh)
            else:
                w.setValue(cfg.get(name,w.value()))
                w.valueChanged.connect(self.refresh)
        self.srt.setChecked(cfg.get('srt',False))
        src=tuple(cfg.get('source',['loop',None]))
        self.fill_sources(keep=src)
        if src in self.devices: self.source.setCurrentIndex(self.devices.index(src))
        self.provider.setCurrentIndex(cfg.get('provider',0))
        self.provider.currentIndexChanged.connect(self.switch)
        self.switch()
        self.key.textChanged.connect(self.remember)
        self.rate.valueChanged.connect(self.remember)
        self.hot=bool(user.RegisterHotKey(wt.HWND(int(self.winId())),123,0x4000,0x77))
        if not self.hot: self.status.setText('F8 занята другой программой. Используйте кнопку запуска.')
        self.setAcceptDrops(True)
        self.vswitch()
        self.button()
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(80)
        self.meters()
    def nativeEvent(self,typ,msg):
        if wt.MSG.from_address(int(msg)).message==0x312:
            QTimer.singleShot(0,self.toggle)
            return True,0
        return False,0
    def button(self):
        self.start.setText(('Остановить' if self.job else 'Включить субтитры')+('     F8' if self.hot else ''))
    def remember(self):
        i=self.provider.currentIndex()
        if i in eng.CLOUD:
            self.keys[i]=self.key.text().strip()
            self.rates[i]=self.rate.value()
    def switch(self):
        i=self.provider.currentIndex()
        self.form.setRowVisible(self.model,i==0)
        self.form.setRowVisible(self.lang,i!=eng.PARAKEET)
        for w in (self.key,self.rate):
            self.form.setRowVisible(w,i in eng.CLOUD)
        price=self.rates[i]
        self.key.setText(self.keys[i])
        self.rate.setSuffix(' $ / мин' if i==1 else ' ₽ / 15 с')
        self.rate.setValue(price)
        self.tip.setText(['Для слабого ноутбука начните с tiny. При первом запуске модель скачается с Hugging Face. Звук остаётся на компьютере.',
            'Звук отправляется в Deepgram. <a style="color:#75e3cc" href="https://console.deepgram.com/">Получить ключ</a> · Сверьте цену за минуту.',
            'Звук отправляется в Яндекс. Нужен API-ключ сервисного аккаунта с ролью ai.speechkit-stt.user. <a style="color:#75e3cc" href="https://console.yandex.cloud/">Консоль</a>',
            'Parakeet TDT 0.6B v3 · язык определяется автоматически. Модель (~660 МБ) загрузится один раз с Hugging Face. Звук остаётся на компьютере.'][i])
        self.meters()

    def fill_sources(self, keep=None):
        if getattr(self,'job',None): return
        index=self.source.currentIndex()
        current = keep if keep is not None else (
            self.devices[index] if self.devices and 0<=index<len(self.devices) else ('loop',None))
        self.source.blockSignals(True)
        self.source.clear()
        self.devices=[('loop',None),('mic',None)]
        self.source.addItem('Звук компьютера по умолчанию')
        self.source.addItem('Микрофон по умолчанию')
        try:
            found={}
            def grab():
                try: found['speakers'],found['mics']=eng.audio_devices()
                except Exception: pass
            t=threading.Thread(target=grab,daemon=True)
            t.start()
            t.join(10)
            for loop,devices in [(True,found.get('speakers',[])),(False,found.get('mics',[]))]:
                for dev_id,name in devices:
                    self.devices.append(('loop' if loop else 'mic',dev_id))
                    self.source.addItem(('Выход · ' if loop else 'Вход · ')+name)
        except Exception: pass
        try:
            for path,pid,title in appaudio.list_apps():
                name=' '.join(title.split())
                if len(name)>44: name=name[:43]+'…'
                self.devices.append(('app',pid))
                self.source.addItem('Программа · '+name)
        except Exception: pass
        if current in self.devices:
            self.source.setCurrentIndex(self.devices.index(current))
        self.source.blockSignals(False)
    def save(self):
        cfg={name:w.currentIndex() if isinstance(w,QComboBox) else w.value() for name,w in self.fields.items()}
        cfg.update(provider=self.provider.currentIndex(),srt=self.srt.isChecked(),rates=self.rates,
            source=self.devices[self.source.currentIndex()],total=self.total,
            keys=[win32crypt.CryptProtectData(k.encode(),'Live Subtitles',None,None,None,1).hex() if k else '' for k in self.keys])
        home.mkdir(exist_ok=True,parents=True)
        tmp=config.with_suffix('.tmp')
        tmp.write_text(json.dumps(cfg),encoding='utf8')
        tmp.replace(config)
    def openFolder(self):
        folder.mkdir(exist_ok=True,parents=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
    # --- видео ----------------------------------------------------------
    def pick_videos(self):
        files,_=QFileDialog.getOpenFileNames(self,'Выберите видео','',
            'Видео и звук ('+' '.join('*'+e for e in sorted(VIDEO_EXT))+');;Все файлы (*)')
        self.add_videos(files)
    def add_videos(self,paths):
        known={self.vfiles.item(i).data(Qt.UserRole) for i in range(self.vfiles.count())}
        for raw in paths:
            p=Path(raw)
            if p.is_dir():
                found=[q for q in sorted(p.iterdir()) if q.is_file() and q.suffix.lower() in VIDEO_EXT]
            elif p.is_file():
                found=[p]
            else:
                found=[]
            for q in found:
                if str(q) in known: continue
                item=QListWidgetItem(q.name+'    ·  в очереди')
                item.setData(Qt.UserRole,str(q))
                item.setToolTip(str(q))
                self.vfiles.addItem(item)
                known.add(str(q))
        if paths:
            self.tabs.setCurrentWidget(self.video_page)
        self.fill_tracks()
    def fill_tracks(self):
        current=self.vtrack.currentData()
        self.vtrack.blockSignals(True)
        self.vtrack.clear()
        self.vtrack.addItem('Авто (первая дорожка)',None)
        path=None
        if self.vfiles.count():
            path=self.vfiles.item(0).data(Qt.UserRole)
        if path:
            try:
                for t in probe_tracks(path,find_ffmpeg()):
                    self.vtrack.addItem(track_label(t,t['pos']+1),t['pos'])
            except Exception: pass
        if current is not None:
            i=self.vtrack.findData(current)
            if i>=0: self.vtrack.setCurrentIndex(i)
        self.vtrack.blockSignals(False)
    def remove_videos(self):
        for item in self.vfiles.selectedItems():
            self.vfiles.takeItem(self.vfiles.row(item))
    def pick_vdir(self):
        d=QFileDialog.getExistingDirectory(self,'Папка для субтитров')
        if d: self.vdir.setText(d)
    def vswitch(self):
        i=self.vprovider.currentIndex()
        self.video_page.layout().setRowVisible(self.vmodel,i==0)
        self.video_page.layout().setRowVisible(self.vlang,i!=eng.PARAKEET)
    def vbusy(self,on):
        for w in (self.vadd,self.vremove,self.vclear,self.vprovider,self.vmodel,
                  self.vlang,self.vtrack,self.vsame,self.vtxt,self.vdir,self.vbrowse):
            w.setEnabled(not on)
        self.setup.setEnabled(not on)
        self.vstart.setText('Идёт работа…' if on else 'Сделать субтитры')
        self.vcancel.setEnabled(on)
    def vtoggle(self):
        if self.vjob:
            self.vjob.stop.set()
            self.vstatus.setText('Останавливаю…')
            self.vcancel.setEnabled(False)
            return
        if not self.vfiles.count():
            self.vstatus.setText('Добавьте хотя бы один файл.')
            return
        i=self.vprovider.currentIndex()
        if i in eng.CLOUD and not self.keys[i]:
            self.vstatus.setText('Сначала задайте API-ключ на вкладке «Распознавание».')
            return
        files=[self.vfiles.item(k).data(Qt.UserRole) for k in range(self.vfiles.count())]
        for k in range(self.vfiles.count()):
            self.vfiles.item(k).setText(Path(files[k]).name+'    ·  в очереди')
            self.vfiles.item(k).setForeground(QColor('#e5edf5'))
        self.vjob=VideoJob(i,self.keys[i] if i in eng.CLOUD else '',self.vmodel.currentText(),
            ['ru','en'][self.vlang.currentIndex()],files,folder,self.rates[i],
            srt_dir=None if self.vsame.isChecked() else (self.vdir.text().strip() or None),
            make_txt=self.vtxt.isChecked(),track=self.vtrack.currentData())
        self.vlog.clear()
        self.vbar.setValue(0)
        self.vbusy(True)
        self.save()
        threading.Thread(target=self.vjob.run,daemon=True).start()
    def vstop(self):
        if self.vjob:
            self.vjob.stop.set()
            self.vstatus.setText('Останавливаю…')
            self.vcancel.setEnabled(False)
    def vmark(self,index,text,ok):
        item=self.vfiles.item(index)
        if item:
            item.setText(Path(item.data(Qt.UserRole)).name+'    ·  '+text)
            item.setForeground(QColor('#74e0c3' if ok else '#ff9d8a'))
    def vfinish(self):
        j=self.vjob
        self.vjob=None
        row=self.total[j.engine]
        row[0]+=j.minutes*600
        if j.engine==1: row[1]+=j.minutes*self.rates[1]
        elif j.engine==2: row[1]+=j.minutes*4*self.rates[2]
        self.vbusy(False)
        self.vbar.setValue(0)
        self.vstatus.setText(f'Готово: {j.done} файл(ов) · {j.minutes:.0f} мин')
        self.save()
    def dragEnterEvent(self,event):
        if event.mimeData().hasUrls(): event.acceptProposedAction()
    def dropEvent(self,event):
        self.add_videos([u.toLocalFile() for u in event.mimeData().urls()])
    def refresh(self):
        self.preview.update()
        self.overlay.place()
    def example(self):
        if self.job: return
        self.showText(self.preview.words)
    def showText(self,s):
        self.last=time.monotonic()
        self.overlay.words=s
        self.overlay.place()
        self.overlay.show()
    def toggle(self):
        if self.job:
            self.job.stop.set()
            self.start.setText('Останавливаю…')
            self.overlay.hide()
            return
        i=self.provider.currentIndex()
        if i in eng.CLOUD and (not self.keys[i] or not self.keys[i].isascii() or any(c.isspace() for c in self.keys[i])):
            self.status.setText('Проверьте API-ключ выбранного сервиса.')
            return
        self.save()
        self.overlay.hide()
        self.history=''
        self.job=Session(i,self.keys[i],self.model.currentText(),['ru','en'][self.lang.currentIndex()],
            self.devices[self.source.currentIndex()],self.rates[i],folder if self.srt.isChecked() else None)
        self.status.setText('Запуск…')
        self.active(True)
        threading.Thread(target=self.job.run,daemon=True).start()
    def active(self,on):
        for w in (self.setup,self.test,self.srt): w.setEnabled(not on)
        self.video_page.setEnabled(not on)
        self.button()
    def meters(self):
        rows=[]
        for i,(frames,cost) in enumerate(self.total):
            if self.job and i==self.job.engine:
                frames+=self.job.frames
                cost+=self.job.cost
            unit='$' if i==1 else '₽'
            if i not in eng.CLOUD:
                rows.append(f'{providers[i].split()[0]}     {frames/600:.1f} мин     локально')
                continue
            rows.append(f'{providers[i].split()[0]}     {frames/600:.1f} мин     ≈ {cost:.3f} {unit}')
        self.stats.setText('\n'.join(rows))
        if self.job:
            j=self.job
            if j.engine not in eng.CLOUD:
                self.meter.setText(f'Сеанс   {j.frames/600:.1f} мин   ·   локально')
                return
            self.meter.setText(f'Сеанс   {j.frames/600:.1f} мин     ≈ {j.cost:.3f} '+('$' if j.engine==1 else '₽'))
        else: self.meter.setText('Всего   ·   '+rows[self.provider.currentIndex()])
    def tick(self):
        if time.monotonic()-self.last>5:
            self.overlay.hide()
            self.history=''
        while self.job:
            j=self.job
            try: e=j.events.get_nowait()
            except queue.Empty: break
            if e[0]=='status': self.status.setText(e[1])
            elif e[0]=='caption' and not j.stop.is_set():
                words=(self.history+' '+e[1]).strip()
                self.showText(words)
                if e[2]: self.history=words[-600:]
            elif e[0]=='end':
                self.finish()
        while self.vjob:
            j=self.vjob
            try: e=j.events.get_nowait()
            except queue.Empty: break
            if e[0]=='status': self.vstatus.setText(e[1])
            elif e[0]=='progress': self.vbar.setValue(int(e[1]*100))
            elif e[0]=='log': self.vlog.appendPlainText(e[1])
            elif e[0]=='file': self.vmark(e[1],e[2],e[3])
            elif e[0]=='end': self.vfinish()
        self.meters()
    def finish(self):
        j=self.job
        row=self.total[j.engine]
        row[0]+=j.frames
        row[1]+=j.cost
        self.job=None
        self.overlay.hide()
        if not self.status.text().startswith('Ошибка'):
            self.status.setText('Остановлено'+(' · SRT сохранён' if j.count else ''))
        self.active(False)
        self.save()
    def closeEvent(self,event):
        if self.hot: user.UnregisterHotKey(wt.HWND(int(self.winId())),123)
        if self.job:
            self.job.stop.set()
            self.finish()
        if self.vjob:
            self.vjob.stop.set()
        self.save()
        self.overlay.close()
        event.accept()

style="""
QWidget{background:#121b28;color:#e5edf5;font:15px 'Segoe UI'}
QTabWidget::pane{border:1px solid #304055;border-radius:9px}
QTabBar::tab{padding:9px 13px;color:#acbdd2;border-bottom:2px solid #304055}
QTabBar::tab:selected{color:#70edcd;border-color:#70edcd}
QComboBox,QSpinBox,QDoubleSpinBox,QLineEdit,QPushButton{background:#203045;border:1px solid #374b63;border-radius:6px;padding:6px 10px;min-height:21px}
QPushButton:hover{background:#2c425d}
QPushButton#primary{background:#6ce4c2;color:#10242e;font-weight:700;font-size:17px;padding:12px}
QPushButton#primary:hover{background:#9df2d9}
QWidget:disabled{color:#8498ad}
QComboBox QAbstractItemView{background:#1a2636;color:#e5edf5;border:1px solid #304055;selection-background-color:#315c6b;selection-color:#ffffff;outline:0}
"""
if __name__=='__main__':
    app=QApplication(sys.argv)
    app.setStyle('Fusion')
    app.setStyleSheet(style)
    w=Window()
    if '--parakeet' in sys.argv:
        w.vprovider.setCurrentIndex(eng.PARAKEET)
    files=[a for a in sys.argv[1:] if not a.startswith('--') and Path(a).exists()]
    if files:
        w.add_videos(files)
        if '--start' in sys.argv:
            QTimer.singleShot(600,w.vtoggle)
    w.show()
    sys.exit(app.exec())
