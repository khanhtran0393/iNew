"""Inspect actual concurrent FFmpeg processes using the audited real video."""
import asyncio
import json
from pathlib import Path
import sys
import time
import psutil

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT));sys.dont_write_bytecode=True
from app.services import proc

async def main():
    source=Path.home()/'AppData/Local/Temp/inew-audit-20261207/workflow-qa/data/outputs/custom_video_e48c1d67bbee40ec9e1b15e6e3782cc7.mp4'
    assert source.is_file()
    command=[proc.FFMPEG_BIN,'-v','error','-re','-i',str(source),'-t','2','-f','null','-']
    jobs=[asyncio.create_task(proc.run_process_async(command,timeout=15)) for _ in range(3)]
    seen=[];ticks=0;start=time.perf_counter()
    while not all(job.done() for job in jobs):
        children=psutil.Process().children(recursive=True)
        seen.append(sum(p.name().lower()=='ffmpeg.exe' for p in children if p.is_running()))
        ticks+=1
        await asyncio.sleep(.05)
    outputs=await asyncio.gather(*jobs)
    assert max(seen)==2 and all(result[0]==0 for result in outputs),(seen,outputs)
    # A waiting cancellation must not acquire a slot later or leak its future process.
    first=[asyncio.create_task(proc.run_process_async(command,timeout=15)) for _ in range(2)]
    await asyncio.sleep(.3)
    waiting=asyncio.create_task(proc.run_process_async(command,timeout=15));await asyncio.sleep(.15);waiting.cancel()
    try:await waiting
    except asyncio.CancelledError:pass
    result=await asyncio.gather(*first);assert all(r[0]==0 for r in result)
    health=await proc.run_process_async([proc.FFMPEG_BIN,'-version'],timeout=5);assert health[0]==0
    assert not [p for p in psutil.Process().children(recursive=True) if p.name().lower()=='ffmpeg.exe' and p.is_running()]
    evidence={'passed':True,'maximum_actual_ffmpeg_children':max(seen),'actual_process_exitcodes':[r[0] for r in outputs],
              'event_loop_ticks':ticks,'wall_seconds':round(time.perf_counter()-start,2),'cancelled_waiter_spawned_process':False,'final_diagnostic_exitcode':health[0]}
    path=ROOT/'output/productivity-repair/resource-gates.json';path.write_text(json.dumps(evidence,indent=2),encoding='utf-8')
    print(json.dumps(evidence),flush=True)

if __name__=='__main__':asyncio.run(main())
