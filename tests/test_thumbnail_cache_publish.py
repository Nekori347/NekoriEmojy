from threading import Event

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from test_phase2_interaction import wait_until


def test_decode_result_arrives_while_optional_disk_cache_write_is_blocked(tmp_path, monkeypatch):
    from fluent_ui.components.emoji_card import (_ThumbnailLoadTask, _ThumbnailWriteTask,
                                                  _thumbnail_pool, _thumbnail_write_pool)
    app = QApplication.instance() or QApplication([])
    source = tmp_path / 'source.png'
    image = QImage(320, 200, QImage.Format_RGB32)
    image.fill(0xffeb5519)
    assert image.save(str(source))
    destination = tmp_path / 'thumb.png'
    entered, release = Event(), Event()
    real = _ThumbnailWriteTask.run

    def gated(writer):
        entered.set()
        assert release.wait(8)
        real(writer)

    monkeypatch.setattr(_ThumbnailWriteTask, 'run', gated)
    results = []
    job = _ThumbnailLoadTask(str(source), 128, 1, cache_file=str(destination))
    job.signals.finished.connect(lambda _path, frame, *_request: results.append(frame))
    _thumbnail_pool.start(job)
    try:
        assert wait_until(entered.is_set)
        assert wait_until(lambda: bool(results))
        assert results[0].width() == 128
        assert results[0].pixelColor(5, 5).name() == '#eb5519'
        assert not destination.exists()
        assert _thumbnail_pool.waitForDone(100)
    finally:
        release.set()
        assert _thumbnail_write_pool.waitForDone(10000)
    assert not QImage(str(destination)).isNull()
