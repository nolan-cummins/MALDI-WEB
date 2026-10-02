"""M1: the compose worker PROCESS.

One dedicated OS process whose entire job is "compose frames in, BGR frames
out" -- the NPM-side-recorder pattern, but as a process so its Python bytecode
runs on its own core, outside the server's GIL. Capture can no longer be
slowed by how heavy the overlay gets.

Transport (all created by the parent, in app.main):
  * one SharedMemory IN ring: the parent copies the filtered grey frame into
    slot k, posts a job dict naming the slot;
  * one SharedMemory OUT ring: the worker writes the composed BGR frame into
    slot k, posts a result dict naming the slot;
  * two multiprocessing.Queues carry the small dicts both ways.

This module is imported by the spawned child in a fresh interpreter, so it
must stay THIN: numpy, cv2 and app.overlay ONLY. Nothing from app.main, no
camera, no pypylon, no state -- a second copy of those in this process is
exactly the bug class M1 exists to avoid.
"""
import multiprocessing as mp
import time

import numpy as np

from . import overlay


def worker_main(cfg, jobs, results, in_name, out_name):
    """Child entry. Runs until it receives a None job (the parent's shutdown
    sentinel), or until the parent's process handle dies.

    cfg: {"in_slots", "in_shape", "in_dtype", "out_slots", "out_shape",
          "out_dtype"}
    Every job: {"seq", "slot", "spec"}. Every result: {"seq", "slot", "ms"}.
    """
    import os, sys
    # Child diagnostics: a spawned process has no console; anything it raises
    # must land somewhere the operator can read.
    log_path = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "logs", "compose_worker_err.log")
    try:
        log_f = open(log_path, "a", buffering=1)
        sys.stderr = log_f
        sys.stdout = log_f
        print(f"--- worker start pid={os.getpid()} "
              f"in={in_name} out={out_name}", flush=True)
    except Exception:
        log_f = None
    from multiprocessing import shared_memory
    try:
        in_shm = shared_memory.SharedMemory(name=in_name, create=False)
        out_shm = shared_memory.SharedMemory(name=out_name, create=False)
    except (FileNotFoundError, OSError):
        # The parent died between spawn and our attach; nothing to serve.
        print("worker: shm attach failed", flush=True)
        return
    try:
        in_bytes = int(np.prod(cfg["in_shape"])) * np.dtype(cfg["in_dtype"]).itemsize
        out_bytes = int(np.prod(cfg["out_shape"])) * np.dtype(cfg["out_dtype"]).itemsize
        in_base = np.frombuffer(in_shm.buf, dtype=np.uint8,
                                count=cfg["in_slots"] * in_bytes)
        out_base = np.frombuffer(out_shm.buf, dtype=np.uint8,
                                 count=cfg["out_slots"] * out_bytes)
        scratch16 = None
        scratch8 = None
        while True:
            job = jobs.get()
            if job is None:
                return
            t0 = time.perf_counter()
            try:
                frame = in_base[job["slot"] * in_bytes:
                                (job["slot"] + 1) * in_bytes] \
                    .view(cfg["in_dtype"]).reshape(cfg["in_shape"])
                dst = out_base[job["slot"] * out_bytes:
                               (job["slot"] + 1) * out_bytes] \
                    .view(cfg["out_dtype"]).reshape(cfg["out_shape"])
                # 12->8-bit in PERSISTENT scratch buffers: zero allocations per
                # frame (the values are identical to compose_bgr's own uint16
                # handling -- same >>4 -- so inline/worker parity holds).
                if frame.dtype == np.uint16:
                    if (scratch16 is None
                            or scratch16.shape != frame.shape):
                        scratch16 = np.empty(frame.shape, np.uint16)
                        scratch8 = np.empty(frame.shape, np.uint8)
                    np.right_shift(frame, 4, out=scratch16)
                    np.copyto(scratch8, scratch16)
                    payload = scratch8
                else:
                    payload = frame
                img = overlay.compose_bgr(payload, job["spec"], dst=dst)
            except Exception:
                # Never let one bad frame kill the worker: report an error
                # result and keep serving. The parent counts and falls back.
                import traceback
                traceback.print_exc()
                results.put({"seq": job["seq"], "slot": job["slot"],
                             "ms": (time.perf_counter() - t0) * 1000.0,
                             "error": traceback.format_exc(limit=3)})
                continue
            results.put({"seq": job["seq"], "slot": job["slot"],
                         "ms": (time.perf_counter() - t0) * 1000.0})
    finally:
        # The parent unlinks; the child only closes its mappings.
        try:
            in_shm.close()
        except Exception:
            pass
        try:
            out_shm.close()
        except Exception:
            pass


class ComposeWorker:
    """Parent-side handle for the compose worker process.

    Lifecycle: created at record start with the first filtered frame's shape,
    reused across sessions, renegotiated if the source changes shape, stopped
    at server shutdown. One job in flight at a time (strict RPC): the filtered
    feed is FIFO, one jobs queue, one worker, one results queue, so seq order
    IS write order and processed.mkv keeps its strictly-increasing invariant
    for free.

    Honesty: every frame this class cannot compose (worker behind, worker
    dead, ring full) is refused and COUNTED, never absorbed -- same policy as
    every other refusal counter in the pipeline.
    """

    IN_SLOTS = 4

    def __init__(self, in_shape, in_dtype):
        import os
        from multiprocessing import shared_memory
        self.in_shape, self.in_dtype = tuple(in_shape), np.dtype(in_dtype)
        self.out_shape = (in_shape[0], in_shape[1], 3)
        self.out_dtype = np.dtype(np.uint8)
        self.in_bytes = int(np.prod(self.in_shape)) * self.in_dtype.itemsize
        self.out_bytes = int(np.prod(self.out_shape)) * self.out_dtype.itemsize
        nonce = f"m1-{os.getpid()}-{self.in_shape[1]}x{self.in_shape[0]}"
        self._in_shm = shared_memory.SharedMemory(
            create=True, size=self.IN_SLOTS * self.in_bytes, name=nonce + "-i")
        self._out_shm = shared_memory.SharedMemory(
            create=True, size=self.IN_SLOTS * self.out_bytes, name=nonce + "-o")
        self.in_name, self.out_name = self._in_shm.name, self._out_shm.name

# --CW2--
        in_base = np.frombuffer(
            self._in_shm.buf, np.uint8,
            count=self.IN_SLOTS * self.in_bytes)
        self.in_arr = in_base.view(self.in_dtype).reshape(
            (self.IN_SLOTS,) + tuple(self.in_shape))
        out_base = np.frombuffer(
            self._out_shm.buf, np.uint8,
            count=self.IN_SLOTS * self.out_bytes)
        self.out_arr = out_base.view(self.out_dtype).reshape(
            (self.IN_SLOTS,) + tuple(self.out_shape))
        ctx = mp.get_context("spawn")
        cfg = {"in_slots": self.IN_SLOTS, "in_shape": self.in_shape,
               "in_dtype": self.in_dtype.name, "out_slots": self.IN_SLOTS,
               "out_shape": self.out_shape, "out_dtype": self.out_dtype.name}
        self.jobs = ctx.Queue()
        self.results = ctx.Queue()
        self.proc = ctx.Process(target=worker_main, daemon=True,
                                args=(cfg, self.jobs, self.results,
                                      self._in_shm.name, self._out_shm.name))
        self.proc.start()
        self.seq = 0
        self.free = list(range(self.IN_SLOTS))
        self.pending = []                # FIFO of outstanding jobs
        self.orphans = {}                # seq -> slot, abandoned by timeout
        self.last_worker_ms = 0.0
        self.refusals = 0                # frames this class could not compose
        self.faults = 0                  # inline fallbacks (worker sick/slow)
        self.last_error = None

    def alive(self):
        return self.proc is not None and self.proc.is_alive()

    def submit(self, frame, spec, source_n):
        """Copy a filtered frame into the IN ring and post the job.

        Pipelined: up to IN_SLOTS-1 jobs may be outstanding; the caller
        collects results one per submission (see step). Returns True, or
        False when there is no free slot or the worker is dead (counted).
        """
        if not self.alive():
            self.refusals += 1
            self.last_error = "worker dead"
            return False
        if not self.free:
            self.refusals += 1
            self.last_error = "no free slot"
            return False
        slot = self.free.pop(0)
        try:
            np.copyto(self.in_arr[slot], frame)
        except Exception as e:
            self.free.append(slot)
            self.refusals += 1
            self.last_error = f"copy: {e}"
            return False
        self.seq += 1
        try:
            self.jobs.put({"seq": self.seq, "slot": slot, "spec": spec})
        except Exception as e:
            self.free.append(slot)
            self.refusals += 1
            self.last_error = f"post: {e}"
            return False
        # Keep a copy of the frame so a fault on THIS seq can still be
        # composed inline later (the queue element is gone by then). Three
        # frames of grey -- bounded by the slot count.
        self.pending.append({"seq": self.seq, "slot": slot,
                             "n": source_n, "frame": frame.copy()})
        return True

    def collect_next(self, timeout=5.0):
        """Collect the OLDEST outstanding result (FIFO 1:1 with jobs).

        Returns (out_view, source_n, frame_copy) -- the frame_copy is for the
        caller's inline fallback when the view itself failed. Orphans a
        result that never arrives within `timeout`: the job's slot stays
        allocated until the late result shows up (the worker will still
        write it), then it is recycled -- never handed to a new submit while
        the worker might still be writing it.
        """
        if not self.pending:
            return None
        head = self.pending[0]
        deadline = time.perf_counter() + timeout
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                # Abandon the head: the caller composes it inline from the
                # copy; its slot is parked until the late result arrives.
                self.faults += 1
                self.last_error = "result timeout"
                self.pending.pop(0)
                self.orphans[head["seq"]] = head["slot"]
                return None, head["n"], head["frame"]
            try:
                res = self.results.get(timeout=remaining)
            except Exception:
                continue
            seq, slot = res["seq"], res["slot"]
            if seq in self.orphans:
                # The late result of an abandoned job: recycle its slot,
                # discard the frame (the caller already composed it inline).
                self.free.append(self.orphans.pop(seq))
                continue
            head = self.pending[0]
            if seq != head["seq"]:
                # Cannot happen with a FIFO worker -- treat defensively as an
                # orphaned slot rather than desynchronizing the ring.
                self.faults += 1
                self.last_error = f"seq mismatch: {seq} != {head['seq']}"
                self.free.append(slot)
                continue
            self.pending.pop(0)
            self.free.append(slot)
            if res.get("error"):
                self.faults += 1
                self.last_error = res["error"].strip().splitlines()[-1]
                return None, head["n"], head["frame"]
            self.last_worker_ms = res["ms"]
            return self.out_arr[slot], head["n"], head["frame"]


    def close(self):
        """Stop the child and release the shared segments. Unlink is the
        parent's job; best-effort so a half-started worker cannot leak."""
        try:
            if self.proc is not None and self.proc.is_alive():
                self.jobs.put(None)
                self.proc.join(2.0)
            if self.proc is not None and self.proc.is_alive():
                self.proc.terminate()
                self.proc.join(1.0)
        except Exception:
            pass
        self.proc = None
        # Drop the numpy views BEFORE closing the mmap: a SharedMemory whose
        # buffer is still exported raises BufferError in __del__ (seen in the
        # check logs) and the segment would be closed but not unlinked.
        self.in_arr = None
        self.out_arr = None
        for shm in (self._in_shm, self._out_shm):
            try:
                shm.close()
            except Exception:
                pass
            try:
                shm.unlink()
            except Exception:
                pass

