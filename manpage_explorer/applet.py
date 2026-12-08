# LinSpectacles - GPL-3.0-or-later
# Copyright (C) 2026 brunonlinespace
from pathlib import Path
import os, threading, sqlite3, re, json, html, time, sys, tempfile, shutil, weakref
from PyQt6.QtCore import Qt, QSettings, QThread, pyqtSignal, QTimer, QUrl, QAbstractTableModel, QModelIndex, QEvent, pyqtSlot
from PyQt6.QtGui import QKeySequence, QShortcut, QFontDatabase, QPalette, QColor, QTextCursor, QIcon, QPixmap, QTextCharFormat
from PyQt6.QtWidgets import (QApplication,QMainWindow,QWidget,QLabel,QPushButton,QHBoxLayout,QVBoxLayout,QPlainTextEdit,QDialog,QTabWidget,QDialogButtonBox,QComboBox,QCheckBox,QSpinBox,QLineEdit,QFileDialog,QMenu,QTextEdit,QMessageBox,QRadioButton,QTableView,QAbstractItemView,QSplitter,QFrame,QSizePolicy)
from ._support import (STANDALONE_STYLESHEET, metadata_font_qss,
                       metadata_font_from_string, default_metadata_font, _export_schema, _slug,
                       _plain_text_export, _csv_export, _markdown_export, ColumnVisibilityController)
from .export_engine import (atomic_export, build_protection, ExportError, StorageError,
                            manual_protection, check_internal_directory, check_internal_file)
from .discovery_engine import manual_paths
from .reader import READER_SCHEMES, READER_SCHEME_ORDER, ManualHighlighter, _REFERENCE_RE
from . import search_engine as engine
from .library_engine import LibraryError, Stopped
APPLET_ID='linspectacles-manpage-explorer'
APPLET_NAME='Manpage Explorer'
APPLET_VERSION='0.1.9'
APPLET_AUTHOR='brunonlinespace'
SECTIONS={'1':'User Commands','2':'System Calls','3':'Library Functions','4':'Special Files and Devices','5':'File Formats and Configuration','6':'Games','7':'Miscellaneous','8':'System Administration','9':'Kernel Routines'}
_workers=set()

class WorkerOwner:
    """Own only active/terminating workers, independently of widget lifetime."""
    def __init__(self):
        self.workers=set(); self.closing=False
    def start(self,worker):
        if self.closing: raise RuntimeError('Applet is closing')
        worker.owner=self; self.workers.add(worker); _workers.add(worker)
        try: worker.start()
        except BaseException:
            self.workers.discard(worker); _workers.discard(worker); worker.owner=None
            raise
    def stop_all(self,*_):
        self.closing=True
        for worker in tuple(self.workers): worker.request_stop()
    def stopped(self):
        return all(worker.wait(0) for worker in tuple(self.workers))


class OwnedWorker(QThread):
    def __init__(self):
        super().__init__(); self.owner=None; self.stop=threading.Event()
        self.finished.connect(self.retire)
    def request_stop(self): self.stop.set()
    @pyqtSlot()
    def retire(self):
        # finished can precede final native thread teardown. Never release a
        # running QThread, even if its widget has already been destroyed.
        if not self.wait(0):
            QTimer.singleShot(25,self.retire); return
        if self.owner is not None:
            self.owner.workers.discard(self); self.owner=None
        _workers.discard(self)


class ScanWorker(OwnedWorker):
    progress=pyqtSignal(str,int,int)
    result=pyqtSignal(object)
    def __init__(self,path):
        super().__init__(); self.path=path
    def run(self):
        try: self.result.emit(('ok',engine.scan(self.path,self.stop,self.progress.emit)))
        except Stopped: self.result.emit(('stopped',None))
        except Exception as exc: self.result.emit(('error',str(exc)))


def shutdown_workers():
    """Last-resort application-exit hook; ordinary window close is deferred."""
    for w in tuple(_workers): w.request_stop()
    deadline=time.monotonic()+3
    for w in tuple(_workers):
        if w.wait(max(0,int((deadline-time.monotonic())*1000))): w.retire()
    if _workers:
        print('Manpage Explorer: worker cleanup still pending at application exit.',file=sys.stderr)


class ReadWorker(OwnedWorker):
    """One bounded reader/search worker per applet; latest request per kind wins."""
    result=pyqtSignal(object)
    def __init__(self,path):
        super().__init__(); self.path=path; self.queue=engine.LatestRequests()
    def submit(self,kind,token,args):
        if self.stop.is_set(): return False
        return self.queue.submit(kind,token,args)
    def cancel(self,*kinds):
        self.queue.cancel(*kinds)
    def run(self):
        try:
            while not self.stop.is_set():
                task=self.queue.take(self.stop)
                if task is None: continue
                kind,token,args,cancel=task
                try:
                    value=engine.execute_read(self.path,kind,args,cancel)
                    if not cancel.is_set() and not self.stop.is_set(): self.result.emit((kind,token,'ok',value))
                except Stopped: pass
                except Exception as exc:
                    if not cancel.is_set() and not self.stop.is_set(): self.result.emit((kind,token,'error',str(exc)))
                finally: self.queue.complete(task)
        finally:
            self.queue.close()
    def request_stop(self):
        self.stop.set(); self.queue.close()


class InventoryModel(QAbstractTableModel):
    """Metadata snapshot, lazily exposed in batches; no per-cell objects."""
    def __init__(self,owner):
        super().__init__(owner); self.owner=owner; self.rows=[]; self.loaded=0; self.snippets={}; self.query=''
    def rowCount(self,parent=QModelIndex()): return 0 if parent.isValid() else self.loaded
    def columnCount(self,parent=QModelIndex()): return 0 if parent.isValid() else len(self.owner.columns)
    def headerData(self,section,orientation,role=Qt.ItemDataRole.DisplayRole):
        if role==Qt.ItemDataRole.DisplayRole and orientation==Qt.Orientation.Horizontal: return self.owner.columns[section][1]
        return None
    def data(self,index,role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0<=index.row()<self.loaded: return None
        record=self.rows[index.row()]; key,label,width,alignment=self.owner.columns[index.column()]
        if role==Qt.ItemDataRole.DisplayRole: return str(record.get(key,''))
        if role==Qt.ItemDataRole.UserRole: return record
        if role==Qt.ItemDataRole.TextAlignmentRole:
            return ((Qt.AlignmentFlag.AlignRight if alignment=='right' else Qt.AlignmentFlag.AlignLeft)|Qt.AlignmentFlag.AlignVCenter).value
        if role==Qt.ItemDataRole.ToolTipRole:
            parts=[]
            if record.get('availability')!='Available': parts.append(f"{record['availability']}: {record['error'] or 'No readable manual text'}")
            if self.query and record['id'] not in self.snippets: self.owner.request_snippets(index.row())
            snippet=self.snippets.get(record['id'],'')
            if snippet: parts.append('Matching text: '+snippet)
            # Qt auto-detects HTML in tooltips. Escape all source content.
            if parts: return '<qt>'+'<br>'.join(html.escape(p).replace('\n','<br>') for p in parts)+'</qt>'
        return None
    def reset_rows(self,rows,query,snippets):
        self.beginResetModel(); self.rows=rows; self.loaded=min(len(rows),engine.RESULT_BATCH); self.query=query; self.snippets=dict(snippets); self.endResetModel()
    def canFetchMore(self,parent=QModelIndex()): return not parent.isValid() and self.loaded<len(self.rows)
    def fetchMore(self,parent=QModelIndex()):
        if self.canFetchMore(parent): self.expose(min(len(self.rows),self.loaded+engine.RESULT_BATCH))
    def expose(self,count):
        count=min(len(self.rows),count)
        if count<=self.loaded:return
        self.beginInsertRows(QModelIndex(),self.loaded,count-1); self.loaded=count; self.endInsertRows()
    def add_snippets(self,values):
        self.snippets.update(values)
        while len(self.snippets)>4*engine.RESULT_BATCH: self.snippets.pop(next(iter(self.snippets)))
        positions=[self.owner._result_positions[i] for i in values if i in self.owner._result_positions and self.owner._result_positions[i]<self.loaded]
        if positions:self.dataChanged.emit(self.index(min(positions),0),self.index(max(positions),self.columnCount()-1),[Qt.ItemDataRole.ToolTipRole])


class InventoryView(QTableView):
    # The shared shell targets QTableWidget in its QSS. Mirror only those rules
    # locally for this model-backed table, without editing any authority QSS.
    def sync_theme(self):
        if getattr(self,'_syncing_theme',False): return
        self._syncing_theme=True
        try:
            ancestors=[]; parent=self.parentWidget()
            while parent is not None:
                ancestors.append(parent.styleSheet()); parent=parent.parentWidget()
            app=QApplication.instance()
            sheets=[app.styleSheet() if app else '']+list(reversed(ancestors))
            rules=[]
            for sheet in sheets:
                for selector,body in re.findall(r'([^{}]+)\{([^{}]*)\}',sheet):
                    relevant=[s.strip().replace('QTableWidget','QTableView') for s in selector.split(',') if re.search(r'\bQTableWidget\b',s)]
                    if relevant: rules.append(', '.join(relevant)+' {'+body+'}')
            style='\n'.join(rules)
            if self.styleSheet()!=style: self.setStyleSheet(style)
        finally: self._syncing_theme=False
    def changeEvent(self,event):
        super().changeEvent(event)
        if event.type()==QEvent.Type.StyleChange: self.sync_theme()

class ReaderPathLabel(QLabel):
    """Keep long source paths from expanding the reader pane."""
    def __init__(self,text):
        super().__init__()
        self._full_text=''
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
        self.setText(text)
    def setText(self,text):
        self._full_text=text
        self._update_text()
    def _update_text(self):
        super().setText(self.fontMetrics().elidedText(self._full_text,Qt.TextElideMode.ElideMiddle,max(0,self.contentsRect().width())))
    def resizeEvent(self,event):
        super().resizeEvent(event)
        self._update_text()
    def changeEvent(self,event):
        super().changeEvent(event)
        if hasattr(self,'_full_text') and event.type() in (QEvent.Type.FontChange,QEvent.Type.StyleChange):self._update_text()

class ManualReader(QPlainTextEdit):
    reference=pyqtSignal(str,str)
    def mouseReleaseEvent(self,event):
        super().mouseReleaseEvent(event)
        if event.button()!=Qt.MouseButton.LeftButton or self.textCursor().hasSelection(): return
        cursor=self.cursorForPosition(event.position().toPoint())
        for match in _REFERENCE_RE.finditer(cursor.block().text()):
            if match.start()<=cursor.positionInBlock()<match.end():
                name,section=match.group().rsplit('(',1); self.reference.emit(name,section[:-1]); break

class SafeSettings:
    """Never queue mutations on the real QSettings file.

    Read the existing native settings normally, but serialize changes in an
    isolated, validated staging directory. The live file is replaced only
    through the same atomic writer used by exports. Failed preferences remain
    session-local; no pending real-file QSettings write survives shutdown.
    """
    def __init__(self,index,on_error):
        self.index=index
        original=QSettings(APPLET_AUTHOR,APPLET_NAME)
        self._path=Path(original.fileName())
        self._format=original.format()
        self._notify=weakref.WeakMethod(on_error)
        self._pending={}
        self._initializing=True
        self.error=''

    def fileName(self): return str(self._path)

    def value(self,key,default=None,**kwargs):
        if key in self._pending:
            return self._pending[key]
        reader=QSettings(APPLET_AUTHOR,APPLET_NAME)
        return reader.value(key,default,**kwargs)

    def _guard(self,roots):
        guard=manual_protection(self.index,roots)
        check_internal_directory(guard,self._path.parent)
        check_internal_file(guard,self._path)
        check_internal_file(guard,Path(str(self._path)+'.lock'))
        return guard

    def setValue(self,key,value):
        self.setValues({key:value})

    def setValues(self,values):
        changed=False
        for key,value in values.items():
            if self.value(key)==value:continue
            self._pending[key]=value; changed=True
        if changed and not self._initializing:self._flush()

    def _flush(self):
        if not self._pending:return
        try:
            report={}
            roots=manual_paths(report)
            if report.get('path_failure'):
                raise StorageError('Cannot establish configured manual paths: '+report['path_failure'])
            initial=self._guard(roots)
            self._path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            check_internal_directory(initial,self._path.parent)
            check_internal_file(initial,self._path)
            check_internal_file(initial,Path(str(self._path)+'.lock'))
            first=True
            def factory():
                nonlocal first
                if first:
                    first=False
                    check_internal_directory(initial,self._path.parent)
                    check_internal_file(initial,self._path)
                    return initial
                return self._guard(roots)
            # A private stage confines QSettings' own deferred sync/lock files.
            with tempfile.TemporaryDirectory(prefix='.manpage-settings-',dir=self._path.parent) as directory:
                stage=Path(directory)/self._path.name
                if self._path.exists(): shutil.copyfile(self._path,stage)
                staged=QSettings(str(stage),self._format)
                try:
                    for k,v in self._pending.items(): staged.setValue(k,v)
                    staged.sync()
                    if staged.status()!=QSettings.Status.NoError:
                        raise StorageError('Cannot serialize preferences safely.')
                finally: del staged
                text=stage.read_text(encoding='utf-8')
                atomic_export(self._path,text,factory)
            self._pending.clear(); self.error=''
        except (OSError,ValueError,RuntimeError) as exc:
            self.error=f'Preferences not saved — {self._path}: {exc}'
            callback=self._notify()
            if callback is not None:callback(self.error)

    def finish_initialisation(self):
        self._initializing=False
        self._flush()

    def sync(self):
        # Explicit sync only; the live Qt settings object never queues writes.
        self._flush()


class ManpageTab(QWidget):
    def __init__(self,parent=None):
        self._ready=False
        super().__init__(parent)
        self.columns=[('name','Manpage',155,'left'),('section','Section',75,'left'),('description','Description',250,'left'),('path','Source Path',240,'left'),('availability','Availability',115,'left')]
        self._sort_reverse={}; self._metadata_font=default_metadata_font(); self._closing=False; self._completion_hold=False; self._scan_state='ready'; self._owner=WorkerOwner()
        self.destroyed.connect(self._owner.stop_all)
        self.index=Path(os.environ.get('XDG_CACHE_HOME') or Path.home()/'.cache')/'brunonlinespace'/'manpage-explorer'/'search.sqlite3'
        self.settings=SafeSettings(self.index,self._settings_error)
        self.worker=None; self.records=[]; self.visible_records=[]; self.selected_id=None; self.page_text=''; self.history=[]; self.history_pos=-1; self._sort_column=None; self._display_key=None; self._record_map={}; self._hidden_scroll=None
        self._catalogue_key=None; self._index_state={'state':'Checking','usable':False,'schema':None,'detail':'Catalogue validation pending'}; self._record_ids=set(); self._result_positions={}
        self._applying_results=False; self._sources_snapshot=([],None,None,None); self._presentation=None; self._search_token=0; self._page_token=0; self._snippet_token=0; self._search_pending=False; self._search_failed=False; self._page_pending=False; self._page_request=None; self._snippet_batch=None
        self._export_epoch=0; self._requested_id=None; self._requested_nav=None; self._result_query=''; self._result_section=''; self._scan_message=None
        self.read_worker=ReadWorker(self.index)
        self.read_worker.result.connect(self._read_result)
        self.setup_ui()
        self.favourites=set(self.settings.value('favourites',[],type=list))
        try:
            self._favourite_labels=json.loads(str(self.settings.value('favourite_labels','{}')))
            if not isinstance(self._favourite_labels,dict):self._favourite_labels={}
        except (ValueError,TypeError):self._favourite_labels={}
        layout=self.panel.layout()
        top=QHBoxLayout(); self.reader_title=ReaderPathLabel('Manual Page'); f=self.reader_title.font(); f.setBold(True); f.setPointSize(max(f.pointSize(),11)); self.reader_title.setFont(f); top.addWidget(self.reader_title,1)
        self.back_btn=QPushButton('Back'); self.forward_btn=QPushButton('Forward'); self.fav_btn=QPushButton('Favourites'); self.find_btn=QPushButton('Find...')
        for btn,fn in [(self.back_btn,lambda:self.navigate(-1)),(self.forward_btn,lambda:self.navigate(1)),(self.fav_btn,self.favourites_menu),(self.find_btn,self.show_find)]: btn.clicked.connect(fn); top.addWidget(btn)
        layout.addLayout(top)
        self.find_row=QWidget(); fl=QHBoxLayout(self.find_row); fl.setContentsMargins(0,0,0,0); self.find_entry=QLineEdit(); self.find_entry.setPlaceholderText('Find in manual...'); fl.addWidget(self.find_entry,1)
        for label,fn in [('Previous',lambda:self.find(True)),('Next',lambda:self.find(False)),('Close',self.find_row.hide)]:
            b=QPushButton(label); b.clicked.connect(fn); fl.addWidget(b)
        self.find_entry.returnPressed.connect(lambda:self.find(False)); layout.addWidget(self.find_row); self.find_row.hide()
        self.reader=ManualReader(); self.reader.setObjectName('manualReader'); self.reader.setReadOnly(True); self.reader.setUndoRedoEnabled(False); self.reader.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap); self.reader.reference.connect(self.open_reference); layout.addWidget(self.reader,1)
        self.highlighter=ManualHighlighter(self.reader.document()); self.scheme=str(self.settings.value('reader_scheme','manual-dark')); self.font_size=self.settings.value('reader_font_size',10,type=int); self.apply_reader_scheme(self.scheme)
        self.orientation=str(self.settings.value('orientation','horizontal')); self.set_orientation(self.orientation)
        self.reader_visible=self.settings.value('reader_visible',True,type=bool); self.panel.setVisible(self.reader_visible)
        hidden = self.settings.value('hidden_columns',['path','availability'],type=list)
        if not self.settings.value('availability_column_initialized',False,type=bool):
            hidden = list(dict.fromkeys(hidden + ['availability']))
            self.settings.setValues({'hidden_columns':hidden,'availability_column_initialized':True})
        self.settings.finish_initialisation()
        self.column_visibility.apply_hidden(hidden); self.column_visibility.set_changed_callback(self.save_columns)
        self.search_timer=QTimer(self); self.search_timer.setSingleShot(True); self.search_timer.setInterval(140); self.search_timer.timeout.connect(self.refresh_results)
        self.selection_timer=QTimer(self); self.selection_timer.setSingleShot(True); self.selection_timer.setInterval(45); self.selection_timer.timeout.connect(self.open_selected)
        self.presentation_timer=QTimer(self); self.presentation_timer.setSingleShot(True); self.presentation_timer.timeout.connect(self._present_chunk)
        self._shortcuts=[]
        for key,fn in [('F3',self.toggle_reader),('Ctrl+L',self.toggle_orientation),('Shift+F5',self.load_modules),('Ctrl+/',self.show_options),('Ctrl+F',self.show_find),('Ctrl+G',lambda:self.find(False)),('Ctrl+Shift+G',lambda:self.find(True)),('Alt+Left',lambda:self.navigate(-1)),('Alt+Right',lambda:self.navigate(1)),('Ctrl+D',self.toggle_favourite)]: self.shortcut(key,fn)
        for n in range(1,10): self.shortcut(f'Ctrl+{n}',lambda n=n:self.select_section(str(n)))
        self._scan_finish_timer=QTimer(self); self._scan_finish_timer.setSingleShot(True); self._scan_finish_timer.timeout.connect(self._finish_scan_worker)
        self._close_timer=QTimer(self); self._close_timer.setInterval(50); self._close_timer.timeout.connect(self._poll_close)
        self._close_started=0; self._close_delayed=False
        self._ready=True; self.update_nav()
        app=QApplication.instance()
        app.aboutToQuit.connect(self._flush_settings)
        if not getattr(app,'_manpage_shutdown',False): app.aboutToQuit.connect(shutdown_workers); app._manpage_shutdown=True
        # Start last: no background thread exists if widget construction fails.
        try:
            self._owner.start(self.read_worker); self.reload_catalogue()
        except BaseException:
            self._owner.stop_all(); raise
    def _settings_error(self,message):
        if hasattr(self,'status_lbl'):
            self.set_status(message)

    def setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        dash_layout = QHBoxLayout()
        self.dash_layout = dash_layout
        self.stats_label = QLabel("Total Manpages: 0")
        stats_font = self.stats_label.font()
        stats_font.setBold(True)
        stats_font.setPointSize(max(stats_font.pointSize(), 11))
        self.stats_label.setFont(stats_font)
        dash_layout.addWidget(self.stats_label)
        dash_layout.addStretch(1)

        self.refresh_btn = QPushButton("Scan Manpages")
        self.refresh_btn.clicked.connect(self.load_modules)
        dash_layout.addWidget(self.refresh_btn)

        self.export_btn = QPushButton("Options...")
        self.export_btn.setEnabled(True)
        self.export_btn.clicked.connect(self.show_options)
        dash_layout.addWidget(self.export_btn)
        root.addLayout(dash_layout)

        filter_layout = QHBoxLayout()
        search_label = QLabel("Search:")
        search_label.setStyleSheet("font-weight: 600;")
        filter_layout.addWidget(search_label)

        self.search_entry = QLineEdit()
        self.search_entry.setPlaceholderText("Search manpages...")
        self.search_entry.setMaximumWidth(280)
        self.search_entry.textChanged.connect(self.filter_modules)
        filter_layout.addWidget(self.search_entry)

        self.category_label = QLabel("Section:")
        self.category_label.setStyleSheet("font-weight: 600;")
        filter_layout.addWidget(self.category_label)

        self.category_dropdown = QComboBox()
        self.category_dropdown.addItem("All Sections", "")
        self.category_dropdown.setMinimumWidth(190)
        self.category_dropdown.currentTextChanged.connect(self.filter_modules)
        filter_layout.addWidget(self.category_dropdown)

        self.filter_status_lbl = QLabel("")
        filter_font = self.filter_status_lbl.font()
        filter_font.setItalic(True)
        self.filter_status_lbl.setFont(filter_font)
        filter_layout.addWidget(self.filter_status_lbl)
        filter_layout.addStretch(1)
        root.addLayout(filter_layout)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(self.splitter, 1)

        self.table = InventoryView()
        self.inventory_model = InventoryModel(self)
        self.table.setModel(self.inventory_model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.selectionModel().selectionChanged.connect(self.on_module_select)
        self.table.horizontalHeader().sectionClicked.connect(self.sort_by_section)

        header = self.table.horizontalHeader()
        for index, (_column_id, _label, width, _alignment) in enumerate(self.columns):
            self.table.setColumnWidth(index, width)

        self.column_visibility = ColumnVisibilityController(
            self.table, self.columns, self.set_status
        )
        self.splitter.addWidget(self.table)

        self.panel = QWidget()
        right_layout = QVBoxLayout(self.panel)
        right_layout.setContentsMargins(8, 0, 0, 0)
        self.splitter.addWidget(self.panel)
        self.splitter.setSizes([480, 700])
        self.inventory_model.rowsInserted.connect(lambda *_:self._update_filter_count())
        self.table.sync_theme()

        self.status_lbl = QLabel("Ready - Select an item to inspect properties.")
        status_font = self.status_lbl.font()
        status_font.setItalic(True)
        self.status_lbl.setFont(status_font)
        self.status_lbl.setFrameShape(QFrame.Shape.NoFrame)
        self.status_lbl.setContentsMargins(4, 4, 4, 4)
        root.addWidget(self.status_lbl)

    def sort_by_section(self,section):
        if 0<=section<len(self.columns): self.sort_by(self.columns[section][0])
    def show_error(self,title,text): QMessageBox.critical(self,title,text)
    def set_status(self,text):
        if self._closing or self._scan_state in ('scanning','cancelling') or self._completion_hold:
            self.status_lbl.setToolTip(str(text)); return
        self.status_lbl.setText(text); self.status_lbl.setToolTip('')
    def _scan_status(self,text):
        self.status_lbl.setText(text)
    def _user_status(self):
        if self._scan_state=='ready' and not self._closing:
            self._completion_hold=False
    @pyqtSlot()
    def _flush_settings(self): self.settings.sync()
    def begin_shutdown(self):
        if self._closing:return
        self._closing=True; self._ready=False; self._close_started=time.monotonic()
        for timer in (self.search_timer,self.selection_timer,self.presentation_timer,self._scan_finish_timer):timer.stop()
        self._search_token+=1; self._page_token+=1; self._snippet_token+=1; self._export_epoch+=1
        self._presentation=None; self._page_request=None
        self.refresh_btn.setEnabled(False); self.export_btn.setEnabled(False)
        for widget in (self.search_entry,self.category_dropdown,self.table,self.panel):widget.setEnabled(False)
        for shortcut in self._shortcuts:shortcut.setEnabled(False)
        self._scan_status('Closing — waiting for background operations…')
        self.settings.sync()
        self._owner.stop_all()
    def workers_stopped(self):
        return self._owner.stopped()
    def _poll_close(self):
        if self.workers_stopped():
            self._close_timer.stop(); self.close()
        elif not self._close_delayed and time.monotonic()-self._close_started>=5:
            self._close_delayed=True; self._scan_status('Closing — background cleanup is taking longer than expected…')
    def closeEvent(self,event):
        self.begin_shutdown()
        if not self.workers_stopped():
            event.ignore(); self._close_timer.start(); return
        self._close_timer.stop(); super().closeEvent(event)
    def shortcut(self,key,fn):
        sc=QShortcut(QKeySequence(key),self); sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut); sc.activated.connect(fn); self._shortcuts.append(sc)
    def save_columns(self,*_): self.settings.setValue('hidden_columns',self.column_visibility.hidden_columns())
    def apply_host_settings(self,settings=None,column_visibility_callback=None):
        settings=settings or {}
        # A host's explicit list (including []) is authoritative for this session.
        # Missing/malformed host settings use the locally persisted preference.
        hidden=settings.get('hidden_columns')
        if not isinstance(hidden,(list,tuple)):
            hidden=self.settings.value('hidden_columns',['path','availability'],type=list)
        elif settings.get('availability_column_initialized') is False:
            hidden=list(hidden)+['availability']
        self.column_visibility.apply_hidden(hidden)
        self._metadata_font = metadata_font_from_string(settings.get('metadata_font', ''))
        def changed(*args):
            self.save_columns()
            if column_visibility_callback: column_visibility_callback(*args)
        self.column_visibility.set_changed_callback(changed)
    def set_theme_colors(self,text_bg,text_fg,key_fg,value_fg,status_bg,status_fg):
        self.status_lbl.setStyleSheet(f'QLabel {{ background: {status_bg}; color: {status_fg}; padding: 4px; }}')
        if self._ready: self.apply_reader_scheme(self.scheme); self.table.sync_theme()
    def apply_reader_scheme(self,key):
        scroll=(self.reader.verticalScrollBar().value(),self.reader.horizontalScrollBar().value())
        self.scheme=key if key in READER_SCHEMES else 'manual-dark'; scheme=READER_SCHEMES[self.scheme]
        pal=self.reader.palette(); pal.setColor(QPalette.ColorRole.Base,QColor(scheme['background'])); pal.setColor(QPalette.ColorRole.Text,QColor(scheme['foreground'])); self.reader.setPalette(pal)
        f=QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont); f.setPointSize(max(8,min(24,self.font_size))); self.reader.setFont(f)
        self.reader.setStyleSheet(f"QPlainTextEdit#manualReader {{ background-color: {scheme['background']}; color: {scheme['foreground']}; font-family: \"{f.family()}\"; font-size: {f.pointSize()}pt; }}")
        self.highlighter.configure(scheme,active=True); self.settings.setValues({'reader_scheme':self.scheme,'reader_font_size':self.font_size})
        self.reader.verticalScrollBar().setValue(scroll[0]); self.reader.horizontalScrollBar().setValue(scroll[1])
    def set_orientation(self,value):
        self.orientation='vertical' if value.lower()=='vertical' else 'horizontal'; vertical=self.orientation=='vertical'; self.splitter.setOrientation(Qt.Orientation.Vertical if vertical else Qt.Orientation.Horizontal); self.panel.layout().setContentsMargins(0,8,0,0) if vertical else self.panel.layout().setContentsMargins(8,0,0,0); self.splitter.setSizes([430,330] if vertical else [480,700]); self.settings.setValue('orientation',self.orientation)
    def toggle_orientation(self): self.set_orientation('vertical' if self.orientation=='horizontal' else 'horizontal')
    def set_reader_visible(self,value):
        scroll=(self.reader.verticalScrollBar().value(),self.reader.horizontalScrollBar().value())
        identity=(self.selected_id,self._display_key)
        if not value and self.reader_visible:self._hidden_scroll=(identity,scroll)
        if value and not self.reader_visible:
            if self._hidden_scroll and self._hidden_scroll[0]==identity:scroll=self._hidden_scroll[1]
            self._hidden_scroll=None
        self.reader_visible=bool(value)
        self.panel.setVisible(self.reader_visible)
        if self.reader_visible:
            self.set_orientation(self.orientation)
        self.reader.verticalScrollBar().setValue(scroll[0]); self.reader.horizontalScrollBar().setValue(scroll[1])
        self.settings.setValue('reader_visible',self.reader_visible)
    def toggle_reader(self): self.set_reader_visible(not self.reader_visible)
    def reload_catalogue(self):
        if self._closing:return
        if self._page_pending and self._page_request and not self._requested_id:
            record,_,_,target=self._page_request
            self._requested_id=record['id']; self._requested_nav=target
        self._catalogue_key=None; self.refresh_results(force=True)
    def select_section(self,sec):
        i=self.category_dropdown.findData(sec)
        if i>=0: self.category_dropdown.setCurrentIndex(i)
    def _invalidate_page(self):
        self.selection_timer.stop(); self.presentation_timer.stop()
        if self._presentation is not None:
            self._presentation=None; self.page_text=''; self.selected_id=None; self._display_key=None; self.reader.clear(); self.reader_title.setText('Manual Page — Loading interrupted')
        self._page_token+=1; self._page_pending=True; self._export_epoch+=1
        self.read_worker.cancel('page'); self._page_request=None
        self.reader_title.setToolTip('')
    def _invalidate_search(self):
        self._search_token+=1; self._search_pending=True; self._search_failed=False
        self._snippet_token+=1; self._snippet_batch=None; self.read_worker.cancel('search','snippets'); self._invalidate_page()
    def filter_modules(self,*_):
        if self._ready:
            self._user_status(); self._requested_id=None; self._requested_nav=None; self._sort_column=None; self._invalidate_search(); self.search_timer.start()
            self.filter_status_lbl.setText('Searching…')
    def sort_by(self,column_id):
        if self._closing:return
        self._user_status()
        self._sort_column=column_id; self._sort_reverse[column_id]=not self._sort_reverse.get(column_id,True); self.refresh_results()
    def refresh_results(self,force=False):
        if not self._ready:return
        self.search_timer.stop(); self._invalidate_search(); self._force_page=force
        self.filter_status_lbl.setText('Searching…')
        args=(self.search_entry.text(),self.category_dropdown.currentData() or '',self._sort_column,self._sort_reverse.get(self._sort_column,False),self._catalogue_key)
        self.read_worker.submit('search',self._search_token,args)
    def _generation_current(self,key):
        try: return engine.generation_key(self.index)==key
        except OSError: return False
    @pyqtSlot(object)
    def _read_result(self,message):
        if self._closing:return
        kind,token,status,value=message
        if token!=getattr(self,'_'+{'search':'search','page':'page','snippets':'snippet'}[kind]+'_token'): return
        if (status=='ok' and not self._generation_current(value['key'])) or (status!='ok' and self._catalogue_key is not None and not self._generation_current(self._catalogue_key)):
            self.reload_catalogue(); return
        if kind=='search':
            self._search_pending=False
            if status!='ok':
                self._index_state={'state':'Search failed','usable':bool(self.records),'schema':self._index_state.get('schema'),'detail':value}
                self._search_failed=True; self._page_pending=False; self._requested_id=None; self._requested_nav=None; self.filter_status_lbl.setText('Search failed'); self.update_nav()
                self.set_status(f'Search failed: {value}'); return
            self._apply_search(value)
        elif kind=='page':
            request=self._page_request
            if request is None:return
            if status!='ok': value=dict(body='',error=value,id=request[0]['id'],key=self._catalogue_key)
            self._apply_page(request,value)
        else:
            self._snippet_batch=None
            if status=='ok': self.inventory_model.add_snippets(value['snippets'])
            else: self.set_status(f'Unable to retrieve matching text: {value}')
    def _apply_search(self,result):
        requested=self._requested_id; previous=requested or self.selected_id; navigating=self._requested_nav if requested else None
        self._requested_id=None; self._requested_nav=None
        state=result['state']; self._index_state=state; self._catalogue_key=result['key']
        if 'catalogue' in result:
            self._sources_snapshot=result['diagnostics']; self.records=result['catalogue']; self._record_ids=result['record_ids']; self._record_map={r['id']:r for r in self.records}
            if state['usable']:
                if navigating is not None:
                    _,mapped=engine.reconcile_history(self.history,navigating,self._record_map)
                    navigating=mapped if previous in self._record_map and mapped>=0 else None
                self.history,self.history_pos=engine.reconcile_history(self.history,self.history_pos,self._record_map)
                self._remember_favourites()
            old=self.category_dropdown.currentData(); self.category_dropdown.blockSignals(True); self.category_dropdown.clear(); self.category_dropdown.addItem('All Sections','')
            for sec in result['sections']: self.category_dropdown.addItem(f'{sec} — {SECTIONS.get(sec,"Manual Section")}',sec)
            self.category_dropdown.setCurrentIndex(max(0,self.category_dropdown.findData(old))); self.category_dropdown.blockSignals(False)
            self.stats_label.setText(f'Total Manpages: {len(self.records):,}')
            if not self.worker: self.refresh_btn.setText('Scan Again' if state['usable'] else 'Scan Manpages')
            if not self.worker and not self._scan_message:
                if state['state']=='Not Indexed': self.set_status('Ready — Select Scan Manpages to discover locally installed manuals.')
                else: self.set_status(f"Cached catalogue — {len(self.records)-result['unavailable']:,} readable (including {result['retained']:,} retained), {result['unavailable']:,} unavailable.")
        if (self.category_dropdown.currentData() or '')!=result['section']:
            self._requested_id=requested; self._requested_nav=navigating; self.refresh_results(force=True); return
        self.visible_records=result['rows']; self._result_positions=result['positions']
        self._applying_results=True
        try:
            self.inventory_model.reset_rows(self.visible_records,result['query'],result['snippets'])
            if self.visible_records and (not requested or requested in self._result_positions):
                row=self._result_positions.get(previous,0); self.inventory_model.expose(row+1)
                self.table.setCurrentIndex(self.inventory_model.index(row,0)); self.table.selectRow(row)
            else:
                self.table.clearSelection(); self.table.setCurrentIndex(QModelIndex())
        finally: self._applying_results=False
        self._result_query=result['query']; self._result_section=result['section']; self._update_filter_count()
        if state['state'] not in ('Ready','Not Indexed') and not self.worker:
            self.set_status(f"Index {state['state']} — {state['detail']}. " + ('Word and phrase search active; see Sources.' if not state['fts'] else 'See Sources.'))
        elif not self.visible_records and (result['query'] or result['section']) and not self.worker:
            self.set_status('No manpages match the current filter.')
        if self._scan_message:
            self._scan_status(self._scan_message); self._scan_message=None
        if previous not in self._result_positions:navigating=None
        if requested and requested not in self._result_positions and not self.worker:
            self.set_status('Requested manual was not found in the current catalogue.')
        self.open_selected(force=self._force_page or 'catalogue' in result,navigating=navigating)
    def _update_filter_count(self):
        loaded=self.inventory_model.loaded; total=len(self.visible_records)
        if self._result_query or self._result_section:
            self.filter_status_lbl.setText(f'(Showing {loaded:,} of {total:,} matching manpages)')
        else: self.filter_status_lbl.setText(f'(Showing {loaded:,} of {total:,} manpages)' if loaded<total else '')
    def request_snippets(self,row):
        if self._closing:return
        if self._applying_results or self._search_pending or self._search_failed or not self._result_query:return
        batch=row//engine.RESULT_BATCH
        if batch==self._snippet_batch:return
        self._snippet_batch=batch; self._snippet_token+=1
        ids=[r['id'] for r in self.visible_records[batch*engine.RESULT_BATCH:(batch+1)*engine.RESULT_BATCH] if r['id'] not in self.inventory_model.snippets]
        if ids:self.read_worker.submit('snippets',self._snippet_token,(self._result_query,ids,self._catalogue_key))
        else:self._snippet_batch=None
    def current_record(self):
        index=self.table.currentIndex(); row=index.row()
        return self.visible_records[row] if 0<=row<len(self.visible_records) and self.table.selectionModel().isSelected(index) else None
    def on_module_select(self,*_):
        if self._ready and not self._applying_results:
            self._user_status()
            self._requested_id=None; self._requested_nav=None; self._invalidate_page()
            if not self._search_pending and not self._search_failed:self.selection_timer.start()
    def _reader_current(self):
        if self._closing or self._page_pending or self._search_pending or self._search_failed or not self.page_text:return False
        record=self.current_record()
        return bool(record and self.selected_id==record['id'] and self._display_key==self._catalogue_key and self._generation_current(self._display_key))
    def open_selected(self,force=False,navigating=None):
        if self._closing or self._search_pending or self._search_failed:return
        self._invalidate_page(); r=self.current_record()
        if not r:
            self._page_pending=False; self.selected_id=None; self._display_key=None; self.page_text=''; self.reader_title.setText('Manual Page'); self.reader.clear(); self.update_nav(); return
        ident=r['id']; same=ident==self.selected_id and bool(self.page_text)
        if same and not force and self._display_key==self._catalogue_key and self._generation_current(self._display_key):
            self._page_pending=False; self._commit_navigation(ident,navigating); self._set_reader_tooltip(r); return
        scroll=(self.reader.verticalScrollBar().value(),self.reader.horizontalScrollBar().value()) if same else (0,0)
        self._page_request=(r,same,scroll,navigating)
        self.read_worker.submit('page',self._page_token,(ident,self._catalogue_key))
    def _page_is_current(self,request,value):
        current=self.current_record()
        return bool(self._page_request is request and current and current['id']==request[0]['id']==value['id'] and not self._search_pending and not self._search_failed and value['key']==self._catalogue_key and self._generation_current(value['key']))
    def _apply_page(self,request,value):
        if not self._page_is_current(request,value):
            if not self._generation_current(value['key']):self.reload_catalogue()
            elif self._page_request is request:self.open_selected()
            return
        r,same,scroll,navigating=request; ident=r['id']
        old_text=self.page_text; title=r['path'] + (f" — {r['availability']}" if r.get('availability')!='Available' else '')
        self._set_reader_tooltip(r)
        if not value['error'] and (not same or old_text!=value['body']) and len(value['body'])>65536:
            self._page_pending=True; self.page_text=''; self.selected_id=None; self._display_key=None; self.reader_title.setText(title+' — Loading…'); self.reader.clear()
            self._presentation=(request,value,title,0); self.presentation_timer.start(1); return
        if value['error']:self.reader.setPlainText(f"Unable to display manual: {value['error']}")
        elif not same or old_text!=value['body']:self.reader.setPlainText(value['body'])
        self._finish_page(request,value,title)
    def _present_chunk(self):
        if self._closing or self._presentation is None:return
        request,value,title,offset=self._presentation
        if not self._page_is_current(request,value):
            if not self._generation_current(value['key']):self.reload_catalogue()
            elif self._page_request is request:self.open_selected()
            return
        body=value['body']; end=min(len(body),offset+32768)
        if end<len(body):
            newline=body.rfind('\n',offset,end)
            if newline>=offset:end=newline+1
        cursor=QTextCursor(self.reader.document()); cursor.movePosition(QTextCursor.MoveOperation.End); cursor.insertText(body[offset:end])
        if end<len(body):
            self._presentation=(request,value,title,end); self.presentation_timer.start(1); return
        self._presentation=None; self._finish_page(request,value,title)
    def _finish_page(self,request,value,title):
        if not self._page_is_current(request,value):
            self.reader.clear(); self.selected_id=None; self.page_text=''; self._display_key=None
            if not self._generation_current(value['key']):self.reload_catalogue()
            else:self._invalidate_page()
            return
        r,same,scroll,navigating=request; ident=r['id']; self._page_pending=False; self._page_request=None
        self.reader_title.setText(title)
        if value['error'] or not value['body']:
            self.selected_id=None; self._display_key=None; self.page_text=''
            self.set_status(f"Unable to display {r['name']}({r['section']}): {value['error'] or 'No readable manual text'}")
            self.update_nav(); return
        self.selected_id=ident; self._display_key=value['key']; self.page_text=value['body']
        if not same:
            cursor=self.reader.textCursor(); cursor.movePosition(QTextCursor.MoveOperation.Start); self.reader.setTextCursor(cursor)
        self.reader.verticalScrollBar().setValue(scroll[0]); self.reader.horizontalScrollBar().setValue(scroll[1])
        if r.get('availability')=='Retained' and not self.worker:
            self.set_status(f"Displaying previously acquired content for {r['name']}({r['section']}). Latest acquisition failed; see Sources.")
        self._commit_navigation(ident,navigating)
    def _set_reader_tooltip(self,record):
        lines=[record['path']]
        if record.get('availability')!='Available':
            lines.append(f"{record['availability']}: {record['error'] or 'No readable manual text'}")
        self.reader_title.setToolTip('<qt>'+'<br>'.join(html.escape(str(line)) for line in lines)+'</qt>')
    def _commit_navigation(self,ident,target=None):
        self.history,self.history_pos=engine.commit_history(self.history,self.history_pos,ident,target)
        self.update_nav()
    def update_nav(self):
        self.back_btn.setEnabled(engine.history_target(self.history,self.history_pos,-1,self._record_map) is not None)
        self.forward_btn.setEnabled(engine.history_target(self.history,self.history_pos,1,self._record_map) is not None)
    def open_id(self,ident,navigating=None):
        if self._closing:return False
        self._user_status()
        record=self._record_map.get(ident)
        if not record or record.get('availability')=='Unavailable':return False
        if not self._search_pending and not self._search_failed and ident in self._result_positions:
            self._requested_id=None; self._requested_nav=None
            i=self._result_positions[ident]; self.inventory_model.expose(i+1); self.table.setCurrentIndex(self.inventory_model.index(i,0)); self.table.selectRow(i); self.selection_timer.stop(); self.open_selected(navigating=navigating); return True
        self.search_timer.stop(); self.search_entry.blockSignals(True); self.search_entry.clear(); self.search_entry.blockSignals(False); self.category_dropdown.blockSignals(True); self.category_dropdown.setCurrentIndex(0); self.category_dropdown.blockSignals(False)
        self._requested_id=ident; self._requested_nav=navigating; self.refresh_results(force=True); return True
    def navigate(self,step):
        target=engine.history_target(self.history,self.history_pos,step,self._record_map)
        if target is not None:self.open_id(self.history[target],navigating=target)
    def open_reference(self,name,sec):
        if not self._reader_current():return
        report=self._sources_snapshot[1] or {}
        record=engine.reference_record(self.records,name,sec,report.get('roots',[]))
        if record and record.get('availability')!='Unavailable':self.open_id(record['id'])
        elif not self.worker:
            if record:self.set_status(f'{name}({sec}) is recorded in the catalogue, but no readable content is available.')
            elif not self._index_state['usable']:self.set_status('Scan local manpages before opening references.')
            else:self.set_status(f'{name}({sec}) was not found in the current catalogue.')
    def show_find(self):self.set_reader_visible(True); self.find_row.show(); self.find_entry.setFocus(); self.find_entry.selectAll()
    def find(self,back=False):
        from PyQt6.QtGui import QTextDocument
        if not self._reader_current():return
        query=self.find_entry.text()
        if not query:self.show_find();return
        flags=QTextDocument.FindFlag.FindBackward if back else QTextDocument.FindFlag(0)
        if not self.reader.find(query,flags):
            cursor=self.reader.textCursor(); cursor.movePosition(QTextCursor.MoveOperation.End if back else QTextCursor.MoveOperation.Start); self.reader.setTextCursor(cursor)
            if not self.reader.find(query,flags) and not self.worker:self.set_status('No matching text in current manual.')
    def _remember_favourites(self):
        for ident in self.favourites:
            record=self._record_map.get(ident)
            if record:self._favourite_labels[ident]=f"{record['name']}({record['section']})"
        self._favourite_labels={i:v for i,v in self._favourite_labels.items() if i in self.favourites and isinstance(v,str)}
        self.settings.setValues({'favourites':sorted(self.favourites),'favourite_labels':json.dumps(self._favourite_labels,ensure_ascii=False)})
    def _remove_favourite(self,ident):
        self.favourites.discard(ident); self._remember_favourites()
    def toggle_favourite(self):
        if self._closing:return
        self._user_status()
        if not self._reader_current():return
        if self.selected_id in self.favourites:self._remove_favourite(self.selected_id)
        else:
            self.favourites.add(self.selected_id); self._remember_favourites()
    def _open_favourite(self,ident):
        if not self.open_id(ident) and not self.worker:self.set_status('This favourite is not available in the current catalogue.')
    def favourites_menu(self):
        menu=QMenu(self); action=menu.addAction('Remove current favourite' if self.selected_id in self.favourites else 'Add current favourite'); action.setEnabled(self._reader_current()); epoch=self._export_epoch; action.triggered.connect(lambda checked=False:self.toggle_favourite() if epoch==self._export_epoch else None); menu.addSeparator()
        unavailable=[]
        for ident in sorted(self.favourites,key=lambda i:(self._favourite_labels.get(i,i),i)):
            r=self._record_map.get(ident)
            label=self._favourite_labels.get(ident,f'Unknown manual [{ident}]')
            if r and r.get('availability')!='Unavailable':menu.addAction(label+(' — Retained' if r.get('availability')=='Retained' else ''),lambda checked=False,i=ident:self._open_favourite(i))
            else:unavailable.append((ident,label,'Not in catalogue' if not r else 'No readable content'))
        if unavailable:
            menu.addSection('Unavailable favourites')
            for ident,label,reason in unavailable:
                submenu=menu.addMenu(f'{label} — {reason}'); submenu.addAction('Remove favourite',lambda checked=False,i=ident:self._remove_favourite(i))
        menu.exec(self.fav_btn.mapToGlobal(self.fav_btn.rect().bottomLeft()))
    def load_modules(self):
        if self._closing:return
        if self.worker:
            self.cancel_worker(); return
        self._completion_hold=False; self._scan_message=None
        w=ScanWorker(self.index); self.worker=w; self._scan_state='scanning'
        w.progress.connect(self.scan_progress); w.result.connect(self.scan_result); w.finished.connect(self.scan_finished)
        self.refresh_btn.setText('Stop Scan'); self._scan_status('Discovering local manpages…')
        try: self._owner.start(w)
        except Exception as exc:
            self.worker=None; self._scan_state='ready'; self.refresh_btn.setText('Scan Again' if self._index_state['usable'] else 'Scan Manpages'); self.set_status(f'Unable to start scan: {exc}')
    def cancel_worker(self,*_):
        if self.worker and self._scan_state=='scanning':
            self._scan_state='cancelling'; self.worker.request_stop(); self.refresh_btn.setEnabled(False); self._scan_status('Stopping scan…')
    @pyqtSlot(str,int,int)
    def scan_progress(self,stage,current,total):
        if not self._closing and self.worker is not None and self.sender() is self.worker and self._scan_state=='scanning':
            self._scan_status(f'{stage}: {current:,} of {total:,} ({current*100//total}%)' if total else stage)
    @pyqtSlot(object)
    def scan_result(self,result):
        if self._closing or self.worker is None or self.sender() is not self.worker:return
        state,data=result
        self._scan_state='finishing'; self._completion_hold=True
        if state=='ok':
            self._scan_message=f"Scan complete — {data['readable']:,} readable (including {data['retained']:,} retained), {data['unavailable']:,} unavailable; {data['reused']:,} reused, {data['updated']:,} updated, {data['added']:,} added, {data['removed']:,} removed; {data['fts_updates']:,} search entries written. See Sources for acquisition details."+(' FTS5 unavailable; word and phrase search active.' if not data['fts'] else '')
        elif state=='stopped': self._scan_message='Scan stopped — previous catalogue preserved.'
        elif 'Acquisition storage rejected;' in str(data): self._scan_message=str(data)
        else: self._scan_message=f'Scan failed — {data}. See Sources for attempt details.'
        self._scan_status(self._scan_message); self.refresh_btn.setEnabled(False)
        self.reload_catalogue()
    @pyqtSlot()
    def scan_finished(self):
        if self._closing or self.worker is None or self.sender() is not self.worker:return
        self._finish_scan_worker()
    def _finish_scan_worker(self):
        if self._closing or self.worker is None:return
        if not self.worker.wait(0): self._scan_finish_timer.start(25); return
        self.worker.retire(); self.worker=None; self._scan_state='ready'
        self.refresh_btn.setEnabled(True)
        self.refresh_btn.setText('Scan Again' if self._index_state['usable'] or (self._scan_message or '').startswith('Scan complete') else 'Scan Manpages')
    def show_options(self):
        if not self._closing:
            self._user_status(); Options(self).exec()
    def sources_text(self):
        lines = [
            'Manpage Explorer is read-only. Its catalogue and manual text come from these interfaces.',
            '',
            'Local manual discovery',
            '  manpath — configured local manual directories, when available.',
            '  MANPATH — discovery fallback when manpath is not installed.',
            '  Failed or empty manpath output prevents acquisition writes until source protection can be established.',
            '  /usr/local/share/man/, /usr/share/man/, /usr/local/man/, /usr/man/',
            '  Conventional directories are used when no path is supplied or an empty path component is present.',
            '',
            'Manual sources',
            '  Default-language and English man<section> directories within the discovered roots.',
            '  Local roff files and supported compressed files; resolvable symbolic links and .so aliases.',
            '',
            'Native rendering',
            '  man --local-file --no-hyphenation --no-justification PATH',
            '  Repolindo text normalisation and semantic highlighting.',
            '',
            'Local catalogue and unified search',
            f'  {self.index}',
            '  SQLite catalogue with FTS5 full-text matching and relevance ranking where available; word and phrase fallback otherwise.',
            '',
            'Recorded manual directories (including previously scanned paths)',
        ]
        try:
            snapshot=getattr(self,'_sources_snapshot',None)
            state=self._index_state if snapshot is not None else engine.validation(self.index)
            roots=snapshot[0] if snapshot is not None else engine.sources(self.index)
            if roots:
                lines.extend(f'  {path}' for path in roots)
            elif state['usable']:
                lines.append('  No manual directories recorded.')
            else:
                lines.append('  No completed scan available.')
        except (sqlite3.Error, OSError) as exc:
            lines.append(f'  Unable to read cached sources: {exc}')
        try:
            lines.extend(['', 'Index validation', f"  State: {state['state']}", f"  Database schema: {state['schema'] if state['schema'] is not None else 'Not established'}", f"  {state['detail']}"])
            if snapshot is not None:
                _,committed,attempt,diagnostic_error=snapshot
                if diagnostic_error: lines.append('  Unable to read acquisition diagnostics: '+diagnostic_error)
            else: committed,attempt=engine.acquisition_details(self.index)
            from datetime import datetime, timezone
            def append_report(title, report):
                lines.extend(['', title])
                timestamp = datetime.fromtimestamp(report['timestamp_ns']/1e9, timezone.utc).astimezone()
                lines.append(f'  Recorded: {timestamp.isoformat(timespec="seconds")}')
                if report.get('message'):
                    lines.append('  ' + report['message'])
                counts = report.get('counts', {})
                if counts:
                    if report.get('state') in ('Failed','Cancelled'):
                        lines.append('  Attempt counts below were not committed to the catalogue.')
                    for key,label in [('total','Catalogue records'),('readable','Readable'),('retained','Of which retained'),('unavailable','Unavailable'),('updated','Updated'),('removed','Confirmed removed'),('reused','Reused'),('warnings','Discovery warnings')]:
                        lines.append(f'  {label}: {counts[key]:,}')
                    if 'rendered' in counts:
                        lines.extend(['', 'Cache activity', f"  Documents rendered: {counts['rendered']:,}", f"  Search entries written: {counts['fts_updates']:,}", f"  Search entries removed: {counts['fts_removed']:,}", f"  Complete search index rebuild: {'Yes' if counts['rebuild'] else 'No'}"])
                lines.extend(['', 'Manual directory availability'])
                for entry in report.get('directories', []):
                    lines.append(f"  {entry['path']} — {entry['state']}")
                    if entry.get('detail'):
                        lines.append('    ' + entry['detail'])
                warnings = report.get('warnings', [])
                outcomes = report.get('outcomes', [])
                lines.extend(['', 'Discovery warnings'])
                lines.extend('  ' + warning for warning in warnings)
                if not warnings: lines.append('  None recorded.')
                lines.extend(['', 'Individual acquisition failures'])
                for entry in outcomes:
                    lines.append(f"  {entry['path']} — {entry['state']}: {entry['detail']}")
                if not outcomes: lines.append('  None recorded.')
            if committed:
                append_report('Last committed scan', committed)
            elif state['usable']:
                lines.extend(['', 'Last committed scan', '  Legacy catalogue; detailed acquisition diagnostics were not recorded.'])
            if attempt:
                append_report('Latest unsuccessful scan attempt — ' + attempt['state'] + ' (not committed)', attempt)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            lines.append(f'  Unable to read acquisition diagnostics: {exc}')
        lines.extend([
            '',
            'Important distinctions',
            '  The applet does not download manuals, install packages or modify manual sources.',
            '  The index is a user-local cache of previously collected manual text.',
            '  Total Manpages counts catalogue records, including retained and unavailable entries.',
            '  Opening this tab does not trigger a scan or invoke the formatter.',
        ])
        settings_error=getattr(getattr(self,'settings',None),'error','')
        if settings_error: lines.extend(['','Configuration storage',settings_error])
        return '\n'.join(lines)
    def _export_protection(self):
        return build_protection(self.index, self.settings.fileName(),
                                Path(__file__).resolve().parent.parent,
                                self.records)

    def _write_export(self, destination, text, parent=None):
        try:
            return atomic_export(destination, text, self._export_protection)
        except ExportError as exc:
            QMessageBox.critical(parent or self, 'Export', f'Export not permitted or could not be completed:\n{exc}\n\nChoose another location or resolve the reported problem.')
            self.set_status(f'Export failed: {exc}')
            return None

    def get_export_records(self):
        return [] if self._search_pending or self._search_failed else list(self.visible_records)

    def export_current_data(self):
        # Do not leave an inherited route to the unguarded shared writer.
        self.export_catalogue()

    def export_catalogue(self, columns=None, parent=None):
        if getattr(self,'_closing',False) or getattr(self,'_search_pending',False) or getattr(self,'_search_failed',False):
            QMessageBox.information(parent or self,'Export','Wait for a successful current search before exporting.'); return
        epoch=getattr(self,'_export_epoch',0)
        if not self.visible_records:
            QMessageBox.information(parent or self, 'Export', 'There is no collected data to export yet.')
            return
        columns = self.columns if columns is None else columns
        records = [{column[0]: record.get(column[0], '') for column in columns}
                   for record in self.visible_records]
        order, labels, clean_records = _export_schema(records, columns)
        filters = 'Plain Text (*.txt);;CSV (*.csv);;JSON (*.json);;Markdown (*.md)'
        filename, selected_filter = QFileDialog.getSaveFileName(
            parent or self, f'Export {APPLET_NAME}', f'{_slug(APPLET_NAME)}.txt',
            filters, 'Plain Text (*.txt)')
        if not filename:
            return
        selected_filter = selected_filter or 'Plain Text (*.txt)'
        if selected_filter.startswith('CSV'):
            extension = '.csv'
            text = _csv_export(order, labels, clean_records)
        elif selected_filter.startswith('JSON'):
            extension = '.json'
            text = json.dumps({'applet': APPLET_NAME, 'items': clean_records},
                              indent=2, ensure_ascii=False) + '\n'
        elif selected_filter.startswith('Markdown'):
            extension = '.md'
            text = _markdown_export(APPLET_NAME, order, labels, clean_records, None)
        else:
            extension = '.txt'
            text = _plain_text_export(APPLET_NAME, order, labels, clean_records, None)
        path = Path(filename).expanduser()
        if not path.suffix:
            path = path.with_suffix(extension)
            # The native dialog confirmed the original name, not necessarily
            # the final suffixed destination.
            if os.path.lexists(path) and QMessageBox.question(
                    parent or self, 'Export', f'{path} already exists. Replace it?',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        if epoch!=getattr(self,'_export_epoch',0) or (getattr(self,'_catalogue_key',None) is not None and not self._generation_current(self._catalogue_key)):
            QMessageBox.information(parent or self,'Export','The inventory changed during export selection. Please retry.'); return
        target = self._write_export(path, text, parent)
        if target is not None:
            self.set_status(f'Exported data to {target}')

    def export_manual(self,parent=None):
        if getattr(self,'_closing',False) or getattr(self,'_page_pending',False) or getattr(self,'_search_pending',False) or getattr(self,'_search_failed',False):
            QMessageBox.information(parent or self,'Export','Wait for the selected manual to finish loading.'); return
        if hasattr(self,'_display_key') and not self._reader_current():
            QMessageBox.information(parent or self,'Export','The selected manual is not ready. Please retry.'); return
        epoch=getattr(self,'_export_epoch',0); text=self.page_text
        if not self.page_text:
            QMessageBox.information(parent or self, 'Export', 'There is no rendered manual to export yet.')
            return
        record=self.current_record()
        title=f"{record['name']}({record['section']})" + (f" — {record['availability']}" if record.get('availability')!='Available' else '')
        path,_=QFileDialog.getSaveFileName(parent or self,'Export Manual',title+'.txt','Plain Text (*.txt)')
        if path:
            if epoch!=getattr(self,'_export_epoch',0) or (getattr(self,'_catalogue_key',None) is not None and not self._generation_current(self._catalogue_key)) or (hasattr(self,'_display_key') and not self._reader_current()):
                QMessageBox.information(parent or self,'Export','The selected manual changed. Please retry.'); return
            target = self._write_export(path, text, parent)
            if target is not None:
                self.set_status(f'Exported manual to {target}')

class Options(QDialog):
    def __init__(self,owner):
        super().__init__(owner); self.owner=owner; self.setWindowTitle('Options — Manpage Explorer'); self.resize(980,720); root=QVBoxLayout(self); tabs=QTabWidget(); root.addWidget(tabs,1)
        def page(title):
            w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(12,12,12,12); l.setSpacing(10); tabs.addTab(w,title); return l
        def heading(l,text):
            w=QLabel(text); f=w.font(); f.setBold(True); w.setFont(f); l.addWidget(w)
        def note(l,text):
            w=QLabel(text); w.setWordWrap(True); l.addWidget(w)
        def button(l,text,callback):
            w=QPushButton(text); w.clicked.connect(callback); l.addWidget(w,0,Qt.AlignmentFlag.AlignLeft); return w
        def row(l,label,widget):
            h=QHBoxLayout(); h.addWidget(QLabel(label)); h.addWidget(widget); h.addStretch(); l.addLayout(h)
        l=page('Configuration'); heading(l,'Reader display'); note(l,'Choose how the inventory and Manual Page panes are arranged. These settings are remembered.'); combo=QComboBox(); combo.addItems(['Horizontal','Vertical']); combo.setCurrentText(owner.orientation.title()); combo.currentTextChanged.connect(owner.set_orientation); row(l,'Reader layout:',combo)
        check=QCheckBox('Show Manual Page panel (F3)'); check.setChecked(owner.reader_visible); check.toggled.connect(owner.set_reader_visible); l.addWidget(check)
        scheme=QComboBox()
        for key,value in READER_SCHEMES.items():scheme.addItem(value['label'],key)
        scheme.setCurrentIndex(scheme.findData(owner.scheme)); scheme.currentIndexChanged.connect(lambda _:owner.apply_reader_scheme(scheme.currentData())); row(l,'Reader colours:',scheme)
        size=QSpinBox(); size.setRange(8,24); size.setValue(owner.font_size); size.valueChanged.connect(lambda n:(setattr(owner,'font_size',n),owner.apply_reader_scheme(owner.scheme))); row(l,'Reader font size:',size)
        heading(l,'Local index'); note(l,f"Cached catalogue: {len(owner.records):,} manpages\n{owner.index}\nIndex: {owner._index_state['state']}"); button(l,'Stop Scan' if owner.worker else 'Scan Manpages',lambda:(self.accept(),owner.load_modules())); note(l,'Scan explicitly to discover and index installed manuals. Existing reading remains available during scanning.')
        note(l,'F3 reader panel · Ctrl+L layout · Shift+F5 scan/stop · Ctrl+/ Options · Ctrl+F Find · Ctrl+G next · Ctrl+Shift+G previous · Alt+Left/Right history · Ctrl+D favourite · Ctrl+1–9 section'); l.addStretch()
        # Sources
        sources_page = QWidget()
        sources_layout = QVBoxLayout(sources_page)
        sources_layout.setContentsMargins(12, 12, 12, 12)
        sources_layout.setSpacing(10)

        sources_heading = QLabel("Data Sources")
        sources_heading_font = sources_heading.font()
        sources_heading_font.setBold(True)
        sources_heading_font.setPointSize(max(sources_heading_font.pointSize(), 11))
        sources_heading.setFont(sources_heading_font)
        sources_layout.addWidget(sources_heading)

        sources_note = QLabel(
            "Local Linux manual sources used by this read-only manpage explorer."
        )
        sources_note.setWordWrap(True)
        sources_layout.addWidget(sources_note)

        sources_text = QTextEdit()
        sources_text.setReadOnly(True)
        sources_text.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        chosen_font = getattr(owner, "_metadata_font", None)
        if chosen_font is not None:
            sources_text.setFont(chosen_font)
            sources_text.document().setDefaultFont(chosen_font)
            sources_text.setCurrentFont(chosen_font)
            font_rule = metadata_font_qss(chosen_font)
        else:
            font_rule = ""
        sources_text.setStyleSheet(
            "QTextEdit { "
            + font_rule
            + " background-color: #151719; color: #dcdcdc; "
              "border: 1px solid #333333; }"
        )

        source_key_format = QTextCharFormat()
        source_key_format.setForeground(QColor("#9cdcfe"))
        source_key_format.setFontWeight(600)
        source_value_format = QTextCharFormat()
        source_value_format.setForeground(QColor("#dcdcdc"))

        cursor = sources_text.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        for line in owner.sources_text().splitlines():
            if line and not line[:1].isspace():
                cursor.insertText(line + "\n", source_key_format)
            else:
                cursor.insertText(line + "\n", source_value_format)
        sources_text.setTextCursor(cursor)
        sources_text.moveCursor(QTextCursor.MoveOperation.Start)
        sources_layout.addWidget(sources_text, 1)
        tabs.addTab(sources_page, "Sources")

        # Export — authoritative field selection and bottom-right action.
        export_page = QWidget()
        export_layout = QVBoxLayout(export_page)
        export_layout.setContentsMargins(12, 12, 12, 12)
        export_layout.setSpacing(10)

        export_heading = QLabel("Export details")
        export_heading_font = export_heading.font()
        export_heading_font.setBold(True)
        export_heading.setFont(export_heading_font)
        export_layout.addWidget(export_heading)

        export_note = QLabel("Select the Manpage Explorer details to include in the export, or export the current rendered manual as plain text.")
        export_note.setWordWrap(True)
        export_layout.addWidget(export_note)

        self.export_catalogue_radio = QRadioButton("Displayed inventory")
        self.export_manual_radio = QRadioButton("Current manual (Plain Text)")
        self.export_catalogue_radio.setChecked(True)
        export_layout.addWidget(self.export_catalogue_radio)
        self.export_fields = []
        for column in owner.columns:
            checkbox = QCheckBox(column[1])
            checkbox.setChecked(column[0] not in ('path','availability'))
            self.export_fields.append((column, checkbox))
            export_layout.addWidget(checkbox)
            self.export_catalogue_radio.toggled.connect(checkbox.setEnabled)
        export_layout.addWidget(self.export_manual_radio)
        export_layout.addStretch(1)
        export_row = QHBoxLayout()
        export_row.addStretch(1)
        export_button = QPushButton("Export...")
        export_button.clicked.connect(self._export_selected)
        export_row.addWidget(export_button)
        export_layout.addLayout(export_row)
        tabs.addTab(export_page, "Export")

        # About
        about_page = QWidget()
        about_layout = QVBoxLayout(about_page)
        about_layout.setContentsMargins(24, 20, 24, 18)
        about_layout.setSpacing(8)

        icon_label = QLabel()
        icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_label.setFixedSize(112, 112)
        icon_path = Path(__file__).resolve().parent / "icon.png"
        if icon_path.is_file():
            pixmap = QPixmap(str(icon_path))
            if not pixmap.isNull():
                icon_label.setPixmap(
                    pixmap.scaled(
                        112,
                        112,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
        about_layout.addWidget(icon_label, alignment=Qt.AlignmentFlag.AlignHCenter)

        name = QLabel("<h2 style='margin:0'>Manpage Explorer</h2>")
        name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_layout.addWidget(name)

        version = QLabel(f"Version {APPLET_VERSION}")
        version.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_layout.addWidget(version)

        slogan = QLabel("<b>Expose. Explore. Explain.</b>")
        slogan.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_layout.addWidget(slogan)

        description = QLabel(
            "A read-only LinSpectacles applet for discovering, searching and reading "
            "locally installed Linux manual pages, offline."
        )
        description.setWordWrap(True)
        description.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_layout.addWidget(description)

        details = QLabel(
            "<b>Build:</b> Standalone LinSpectacles applet<br>"
            "<b>Organisation ID:</b> "
            "<a href='https://github.com/linspectacles/'>linspectacles</a><br>"
            f"<b>Applet ID:</b> {APPLET_ID}"
        )
        details.setWordWrap(True)
        details.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction
            | Qt.TextInteractionFlag.TextSelectableByMouse
        )
        details.setOpenExternalLinks(True)
        details.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_layout.addWidget(details)

        copyright_label = QLabel(
            "Copyright © 2026 "
            "<a href='https://github.com/brunonlinespace'>brunonlinespace</a>"
        )
        copyright_label.setOpenExternalLinks(True)
        copyright_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_layout.addWidget(copyright_label)

        license_label = QLabel("Licensed under GNU GPLv3 or later.")
        license_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_layout.addWidget(license_label)

        root_dir = Path(__file__).resolve().parent.parent
        readme_url = QUrl.fromLocalFile(str(root_dir / "README.md")).toString()
        license_url = QUrl.fromLocalFile(str(root_dir / "LICENSE")).toString()
        links = QLabel(
            f"<a href='{readme_url}'>README</a> "
            "&nbsp;·&nbsp; "
            f"<a href='{license_url}'>License</a> "
            "&nbsp;·&nbsp; "
            "<a href='https://github.com/linspectacles/manpage-explorer'>Repository</a>"
        )
        links.setOpenExternalLinks(True)
        links.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_layout.addWidget(links)
        about_layout.addStretch(1)
        tabs.addTab(about_page, "About")

        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Close); buttons.rejected.connect(self.reject); root.addWidget(buttons)

    def _export_selected(self):
        if self.export_manual_radio.isChecked():
            self.owner.export_manual(parent=self)
            return
        selected = [column for column, checkbox in self.export_fields if checkbox.isChecked()]
        if not selected:
            QMessageBox.information(self, 'Export', 'Select at least one detail to export.')
            return
        self.owner.export_catalogue(columns=selected, parent=self)

def create_applet(parent=None):return ManpageTab(parent)
class StandaloneWindow(QMainWindow):
    def __init__(self):
        super().__init__(); self._shutdown_timer=QTimer(self); self._shutdown_timer.setInterval(50); self._shutdown_timer.timeout.connect(self._check_shutdown)
    def _check_shutdown(self):
        tab=self.centralWidget()
        if tab is None or tab.workers_stopped():
            self._shutdown_timer.stop(); self.close()
        elif not tab._close_delayed and time.monotonic()-tab._close_started>=5:
            tab._close_delayed=True; tab._scan_status('Closing — background cleanup is taking longer than expected…')
    def closeEvent(self,event):
        tab=self.centralWidget()
        if tab is not None:
            tab.begin_shutdown()
            if not tab.workers_stopped():
                event.ignore(); self._shutdown_timer.start(); return
        self._shutdown_timer.stop(); super().closeEvent(event)


def run_standalone():
    import sys
    from PyQt6.QtGui import QIcon
    from PyQt6.QtWidgets import QApplication, QMainWindow
    from ._support import STANDALONE_STYLESHEET
    app = QApplication(sys.argv)
    app.setApplicationName(APPLET_NAME)
    app.setOrganizationName(APPLET_AUTHOR)
    icon_path = Path(__file__).resolve().parent / "icon.png"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    app.setStyleSheet(STANDALONE_STYLESHEET)
    window = StandaloneWindow()
    if icon_path.is_file():
        window.setWindowIcon(QIcon(str(icon_path)))
    window.setWindowTitle(f"{APPLET_NAME} {APPLET_VERSION} — LinSpectacles Applet")
    window.resize(1200, 780)
    window.setCentralWidget(create_applet())
    window.show()
    result=app.exec()
    # A direct QApplication.quit() bypasses closeEvent. Keep live QThreads
    # owned until they finish; this is outside the GUI event loop.
    for worker in tuple(_workers):
        worker.request_stop()
        while not worker.wait(100): pass
        worker.retire()
    return result
