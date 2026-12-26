#!/usr/bin/env python3
"""Read/check the real app in an isolated snapshot, with external stages reported separately."""
import json
import os
import sys
sys.dont_write_bytecode=True
os.environ['PYTHONDONTWRITEBYTECODE']='1'

def main():
    from app.services.verification import run_verification
    from app.services.verification_report import report_exit_code
    try:
        result=run_verification()
    except ValueError as exc:
        from app.services.verification import VerificationAlreadyRunning
        if not isinstance(exc, VerificationAlreadyRunning):
            raise
        import time
        now=time.time()
        result={'schema':'inew-real-verification/v1','started_at':now,'finished_at':now,
                'isolated':True,'status':'blocked','checks':[{'name':'verification_singleflight',
                'status':'blocked','detail':str(exc)}],
                'summary':{'passed':0,'failed':0,'blocked':1,'not_run':0},
                'returncode':2}
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return report_exit_code(result)

if __name__=='__main__': raise SystemExit(main())
