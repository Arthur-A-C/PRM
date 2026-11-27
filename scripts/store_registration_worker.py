"""Files worker: active role, organization, approved Dry Run and persisted explicit confirmation."""
import sys
import time
import argparse
import os
import subprocess
import threading
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services.store_config import StoreSettings
from app.services.store_registration_jobs import Jobs, process_one

IDLE=3  # child exit code: nothing was claimable


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--once",action="store_true")
    # Restrict processing to exactly one confirmed item; other batches stay untouched.
    parser.add_argument("--batch")
    parser.add_argument("--sku")
    parser.add_argument("--child",action="store_true",help=argparse.SUPPRESS)
    args=parser.parse_args()
    if bool(args.batch)!=bool(args.sku): parser.error("--batch e --sku devem ser informados juntos.")
    target=["--batch",args.batch,"--sku",args.sku] if args.batch else []
    jobs=Jobs()
    spawned_once=False
    if args.child:
        watchdog=threading.Timer(3300,lambda:os._exit(124))
        watchdog.daemon=True;watchdog.start()
        try: worked=process_one(jobs,StoreSettings(),batch=args.batch,sku=args.sku)
        finally: watchdog.cancel()
        sys.exit(0 if worked else IDLE)
    from app.services.store_resilience import ResilienceSettings
    tuning=ResilienceSettings()
    # Up to PRM_REGISTRATION_CONCURRENCY children at once (default 1); each child claims exactly one item and
    # the queue itself refuses more than that many running items, a paused batch or a retry before its time.
    width=1 if args.batch else tuning.concurrency
    children=[];idle_until=0.0
    def spawn():
        return (subprocess.Popen([sys.executable,str(Path(__file__).resolve()),"--child",*target],
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)),time.monotonic())
    try:
        while True:
            for child,started in list(children):
                if child.poll() is not None:
                    children.remove((child,started))
                    # Nothing claimable (empty queue, limit reached, paused batch or retry not due): wait a bit.
                    if child.returncode==IDLE: idle_until=time.monotonic()+2
                elif time.monotonic()-started>3320:
                    child.kill();child.wait();children.remove((child,started))
                    print("Worker interrompido por timeout; o item expira e é reconciliado pela fila.")
            if args.once and not children and spawned_once: break
            if len(children)<width and time.monotonic()>=idle_until and not (args.once and spawned_once):
                children.append(spawn());spawned_once=True
                time.sleep(tuning.item_pause_seconds)
                continue
            time.sleep(2 if not children else 0.5)
    except KeyboardInterrupt:
        for child,_ in children: child.terminate()
    if args.batch:
        # State and sanitized error only; never plan paths, payloads or credentials.
        with jobs.db() as db:
            row=db.execute("SELECT state,error FROM jobs WHERE batch=? AND sku=?",(args.batch,args.sku)).fetchone()
        print(f"{args.sku}: {row['state']} {row['error']}".strip() if row else "Item não encontrado no lote.")


if __name__=="__main__": main()
