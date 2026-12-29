import asyncio
from utils.transfer_control import UploadGate, memory_ratio, current_job


def test_pressure(tmp_path):
    assert not memory_ratio(tmp_path)
    (tmp_path / "memory.max").write_text("100")
    (tmp_path / "memory.current").write_text("90")
    (tmp_path / "memory.stat").write_text("inactive_file 50")
    assert memory_ratio(tmp_path) == 0.4


def test_pacing():
    async def scenario():
        gate = UploadGate()
        job = {}
        current_job.set(job)
        count = peak = 0

        async def part():
            nonlocal count, peak
            count += 1
            peak = max(count, peak)
            await asyncio.sleep(0.01)
            count -= 1

        await asyncio.gather(*(gate.send(part) for _ in range(5)))
        assert peak == 2
        peak = 0
        gate.throttle(0)
        await asyncio.gather(*(gate.send(part) for _ in range(3)))
        assert peak == 1 and job["upload_waits"] == 1

    asyncio.run(scenario())
