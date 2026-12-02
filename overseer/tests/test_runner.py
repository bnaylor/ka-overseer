import time

import pytest

import runner


def run_and_wait(cmd, timeout_s=10, key=(1, 1)):
    r = runner.Runner(timeout_s=timeout_s, cwd="/")
    done = []
    run = r.start(key, 1, cmd, done.append)
    assert run.done.wait(15)
    return r, run, done


def test_runner_success():
    r, run, done = run_and_wait("echo hi")
    assert run.exit_code == 0
    assert run.tail() == "hi\n"
    assert done == [run]
    assert r.running((1, 1)) is None


def test_runner_failure_code():
    _, run, _ = run_and_wait("exit 3")
    assert run.exit_code == 3 and not run.timed_out


def test_runner_stderr_interleaved():
    _, run, _ = run_and_wait("echo a; echo b 1>&2")
    assert "a\n" in run.tail() and "b\n" in run.tail()


def test_runner_refuses_second_start():
    r = runner.Runner(timeout_s=0.5, cwd="/")
    run = r.start((1, 1), 1, "sleep 2", lambda _r: None)
    assert r.running((1, 1)) is run
    with pytest.raises(runner.AlreadyRunning):
        r.start((1, 1), 2, "echo no", lambda _r: None)
    r.start((1, 2), 3, "true", lambda _r: None)  # a different step is fine
    assert run.done.wait(15)


def test_runner_timeout():
    t0 = time.monotonic()
    _, run, _ = run_and_wait("sleep 5", timeout_s=0.5)
    assert run.timed_out and run.exit_code == -1
    assert time.monotonic() - t0 < 7


def test_runner_tail_capped():
    _, run, _ = run_and_wait("head -c 300000 /dev/zero | tr '\\0' x")
    assert len(run.tail()) == runner.TAIL_BYTES == 65536


def test_follow_streams_and_ends():
    r = runner.Runner(timeout_s=10, cwd="/")
    run = r.start((1, 1), 1, "printf 'a\\nb\\n'", lambda _r: None)
    assert "".join(c for _, c in run.follow()) == "a\nb\n"
    # a late subscriber still gets the retained output
    assert "".join(c for _, c in run.follow()) == "a\nb\n"


def test_follow_offsets_after_truncation():
    _, run, _ = run_and_wait("head -c 300000 /dev/zero | tr '\\0' x")
    chunks = list(run.follow())
    assert chunks[0][0] == 300000 - runner.TAIL_BYTES
    assert sum(len(c) for _, c in chunks) == runner.TAIL_BYTES
    assert list(run.follow(start=300000)) == []
