"""Serial background BigQuery writes with durable, isolated insertion journals."""
import json
import queue
import threading
import uuid
from pathlib import Path

from gelp.cloud.bigquery.row_attempts import mark_rejected, mark_submitted
from gelp.workflows.schedule_recovery import atomic_write


class BackgroundUploads:
    def __init__(self, recovery_path, logger, on_uploaded=None):
        self.directory = Path(str(recovery_path) + '.uploads')
        self.directory.mkdir(parents=True, exist_ok=True)
        self.logger = logger
        self.on_uploaded = on_uploaded
        self.queue = queue.Queue()
        self.failed = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def submit(self, measurements, configuration_id):
        if not measurements or not configuration_id:
            raise ValueError('Background upload requires measurements and configuration')
        journal = self.directory / (uuid.uuid4().hex + '.json')
        state = {'configuration_id': configuration_id, 'attempts': {}, 'status': 'queued',
                 'measurement_ids': [item['measurement_id'] for item in measurements]}
        self._save(journal, state)
        self.queue.put((list(measurements), journal, state))

    @staticmethod
    def _save(path, state):
        atomic_write(path, (json.dumps(state, indent=2) + '\n').encode())

    def _run(self):
        while True:
            job = self.queue.get()
            try:
                if job is None:
                    return
                from gelp.cloud.bigquery.measurements import write_measurements
                measurements, path, state = job
                def submitted(ids):
                    mark_submitted(state['attempts'], ids)
                    state['status'] = 'uploading'
                    self._save(path, state)
                def rejected(ids):
                    mark_rejected(state['attempts'], ids)
                    self._save(path, state)
                ok = write_measurements(measurements, state['configuration_id'], logger=self.logger,
                                        before_insert=submitted, rejected_rows=rejected)
                state['status'] = 'submitted' if ok else 'failed'
                self._save(path, state)
                if ok and self.on_uploaded is not None:
                    self.on_uploaded(len(measurements))
                if not ok:
                    self.failed = True
                    self.logger('-> Background BigQuery upload failed; local spectra remain available for reconciliation')
            except Exception as exc:
                self.failed = True
                self.logger(f'-> Background BigQuery upload error; local spectra preserved: {exc}')
            finally:
                self.queue.task_done()

    def finish(self):
        self.queue.put(None)
        self.thread.join()
        return not self.failed


def merge_upload_journals(recovery):
    """Import each completed/crashed journal once, before cloud reconciliation."""
    from gelp.cloud.bigquery.row_attempts import mark_submitted
    if getattr(recovery, 'path', None) is None:
        return
    directory = Path(str(recovery.path) + '.uploads')
    merged = set(recovery.data.get('background_upload_journals_merged', []))
    changed = False
    for path in sorted(directory.glob('*.json')):
        if path.name in merged:
            continue
        state = json.loads(path.read_text(encoding='utf-8'))
        attempts = recovery.data.setdefault('cloud_repair_attempts', {})
        for measurement_id, ranges in state['attempts'].items():
            for low, high in ranges:
                mark_submitted(attempts, (f'{measurement_id}:{i}' for i in range(low, high)))
        merged.add(path.name)
        changed = True
    if changed:
        recovery.data['background_upload_journals_merged'] = sorted(merged)
        recovery.save()
