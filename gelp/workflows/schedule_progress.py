"""Thread-safe, run-scoped estimates for the Schedule log progress display."""
import json
import threading
import time


def _number(value, default=0.0):
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def estimate_block_seconds(block):
    kind = str(block.get('type') or '').lower()
    if kind == 'chronogram':
        try:
            plan = block.get('chronogram_plan') or []
            if isinstance(plan, str):
                plan = json.loads(plan)
            if plan and 'duration_s' in plan[0]:
                return max(1.0, sum(_number(stage.get('duration_s')) for stage in plan))
        except (ValueError, TypeError, KeyError):
            pass
    if kind in ('measurement', 'chronogram'):
        per_frame = max(0.5, _number(block.get('integration_time_ms'), 50) / 1000
                        * max(1, _number(block.get('scans_avg'), 1)) * 1.2)
        return max(1.0, _number(block.get('duration_s')), per_frame * max(1, _number(block.get('repetitions'), 1)))
    if kind == 'pump':
        return max(1.0, _number(block.get('duration_s')))
    return 2.0


class ScheduleProgress:
    def __init__(self):
        self.lock = threading.RLock()
        self.state = {'run_id': None, 'phase': 'idle', 'percent': 0, 'text': 'No sequence running'}
        self.weights = []
        self.index = 0
        self.captured = 0
        self.uploaded = 0
        self.verified = 0
        self.verification_total = 0
        self.requires_verification = False
        self.upload_failed = False
        self.generation = 0
        self.overlap = None
        self.current_fraction = 0.0

    def snapshot(self):
        with self.lock:
            if self.overlap and self.state["phase"] == "sequence":
                self._sequence(self.current_fraction, self.state["text"])
            return dict(self.state)

    def start(self, run_id, name, blocks, resume_index=0):
        with self.lock:
            self.generation += 1
            self.overlap = None
            self.current_fraction = 0.0
            self.weights = [estimate_block_seconds(b) for b in blocks]
            self.index = min(max(0, resume_index), len(self.weights))
            self.captured = self.uploaded = self.verified = self.verification_total = 0
            self.upload_failed = False
            self.requires_verification = name in {'XY_SCAN', 'TUNNING', 'CALIBRATION_CHRONOGRAM'}
            self.state = {'run_id': run_id, 'phase': 'sequence', 'percent': 0,
                          'text': f'Sequence: {name}', 'name': name}
            self._sequence(0, f'Sequence: {name}')

    def start_overlap(self, run_id, boundary, duration, resume_index=0):
        """Account for the initial timed pump running alongside setup blocks."""
        with self.lock:
            if self.state.get('run_id') != run_id or self.state['phase'] != 'sequence':
                return
            start = max(1, resume_index)
            self.overlap = {'boundary': boundary, 'start': start,
                            'duration': duration, 'started': time.monotonic()}
            self._sequence(self.current_fraction, self.state['text'])

    def _sequence(self, fraction, text):
        fraction = min(1.0, max(0.0, fraction))
        self.current_fraction = fraction
        total = sum(self.weights) or 1.0
        done = sum(self.weights[:self.index])
        if self.index < len(self.weights):
            done += self.weights[self.index] * fraction
        overlap = self.overlap
        if overlap:
            boundary, start = overlap['boundary'], overlap['start']
            duration = overlap['duration']
            setup = sum(self.weights[start:boundary])
            prefix = sum(self.weights[1:start])
            total = prefix + max(duration, setup) + sum(self.weights[boundary:])
            if self.index < boundary:
                setup_done = sum(self.weights[start:max(start, self.index)])
                if start <= self.index < boundary:
                    setup_done += self.weights[self.index] * fraction
                elapsed = min(duration, max(0.0, time.monotonic() - overlap['started']))
                # Both the timer and setup must finish before the next block.
                remaining = max(duration - elapsed, setup - setup_done, 0.0)
                done = prefix + max(duration, setup) - remaining
            else:
                done = prefix + max(duration, setup) + sum(self.weights[boundary:self.index])
                if self.index < len(self.weights):
                    done += self.weights[self.index] * fraction
        self.state.update(percent=min(99.0, 100 * done / (total or 1.0)), text=text,
                          remaining_s=max(0.0, total - done))

    def step(self, run_id, index, name, fraction=0.0, detail=''):
        with self.lock:
            if self.state.get('run_id') != run_id or self.state['phase'] != 'sequence':
                return
            self.index = index
            self._sequence(fraction, f'Step {index + 1}/{len(self.weights)}: {name}' + (f' · {detail}' if detail else ''))

    def capture(self, run_id):
        with self.lock:
            if self.state.get('run_id') == run_id:
                self.captured += 1
                if self.state['phase'] == 'cloud':
                    self._cloud()

    def upload(self, run_id, count):
        with self.lock:
            if self.state.get('run_id') == run_id:
                self.uploaded += count
                if self.state['phase'] == 'cloud':
                    self._cloud()

    def failed_upload(self, run_id):
        with self.lock:
            if self.state.get('run_id') == run_id:
                self.upload_failed = True

    def seed_verified(self, run_id, count):
        with self.lock:
            if self.state.get('run_id') == run_id:
                self.captured += count
                self.uploaded += count

    def verification(self, run_id, done, total, status='verifying'):
        with self.lock:
            if self.state.get('run_id') != run_id:
                return
            self.verified, self.verification_total = done, total
            if self.state['phase'] == 'cloud':
                self._cloud(status)

    def verification_if_generation(self, run_id, generation, done, total):
        with self.lock:
            if self.generation == generation:
                self.verification(run_id, done, total)

    def cloud(self, run_id):
        with self.lock:
            if self.state.get('run_id') != run_id:
                return
            self.state.update(phase='cloud', percent=0, remaining_s=None)
            self._cloud()

    def _cloud(self, status='verifying'):
        count = self.captured
        upload_fraction = min(1.0, self.uploaded / count) if count else 1.0
        verify_fraction = min(1.0, self.verified / self.verification_total) if self.verification_total else 0.0
        percent = 100 * ((upload_fraction + verify_fraction) / 2 if self.requires_verification else upload_fraction)
        self.state.update(percent=min(99.0, percent),
                          text=f'Cloud: uploaded {min(self.uploaded, count)}/{count} · verified {self.verified}/{self.verification_total} · {status}')

    def finish(self, run_id, status):
        with self.lock:
            if self.state.get('run_id') != run_id:
                return
            if status == 'verified':
                self.state.update(phase='complete', percent=100.0, text='Cloud upload and verification complete')
            elif status == 'complete':
                self.state.update(phase='complete', percent=100.0, text='Sequence complete')
            else:
                self.state.update(text=status)

    def waiting(self, run_id, text):
        with self.lock:
            if self.state.get('run_id') == run_id:
                self.state.update(text=text, remaining_s=None)
