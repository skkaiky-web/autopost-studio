import sys
import tempfile
import threading
import unittest
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from clip_titles import save_text
from clips import Cancelled, promote, run_ffmpeg
from supoclip import import_archive


class SupoClipImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.projects = self.root / 'projetos'
        self.stop = threading.Event()

    def bundle(self, entries, name='cortes.zip'):
        path = self.root / name
        with ZipFile(path, 'w', ZIP_DEFLATED) as archive:
            for filename, content in entries:
                archive.writestr(filename, content)
        return path

    def load(self, archive):
        return import_archive(archive, self.projects, self.stop, lambda _: None)

    def test_reimport_reuses_media_titles_and_queue_entry(self):
        video = self.root / 'input.mp4'
        run_ffmpeg(['-f', 'lavfi', '-i', 'color=s=64x64:d=1', '-c:v', 'libx264', str(video)], self.stop)
        data = video.read_bytes()
        folder, project = self.load(self.bundle([('01-inicio.mp4', data), ('02-copia.mp4', data)]))
        self.assertEqual(len(project['clips']), 1)
        save_text(folder, project, 0, 'Título revisado', 'Descrição revisada')
        folder2, reopened = self.load(self.bundle([('Part 01 - Renomeado.mp4', data)], 'outro.zip'))
        self.assertEqual(folder, folder2)
        self.assertEqual(reopened['clips'][0]['title'], 'Título revisado')
        queue = self.root / 'fila'
        queue.mkdir()
        self.assertEqual(len(promote(folder, reopened, [0], queue)), 1)
        save_text(folder, reopened, 0, 'Outro título', 'Descrição revisada')
        self.assertFalse(promote(folder, reopened, [0], queue))
        self.assertEqual(len(list(queue.glob('*.mp4'))), 1)

    def test_invalid_and_cancelled_import_leave_no_project(self):
        archive = self.bundle([('../fora.mp4', b'invalid')])
        with self.assertRaises(ValueError):
            self.load(archive)
        self.assertEqual(list(self.projects.iterdir()), [])
        self.stop.set()
        with self.assertRaises(Cancelled):
            self.load(archive)
        self.assertEqual(list(self.projects.iterdir()), [])
