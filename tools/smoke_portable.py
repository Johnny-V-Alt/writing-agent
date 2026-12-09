"""Start with stdlib only (-S), an explicit empty data directory, and no model calls."""
import json,os,pathlib,socket,subprocess,sys,tempfile,time,urllib.request


def main():
    root=pathlib.Path(__file__).resolve().parents[1]
    with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    flags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    with tempfile.TemporaryDirectory(prefix='novel-agent-portable-') as directory:
        process=subprocess.Popen([sys.executable,'-S','-B',str(root/'run.py'),'--host','127.0.0.1','--port',str(port),'--data',directory],
            cwd=directory,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,creationflags=flags)
        report={'mode':'empty default configuration, no model calls','stdlib_only':True,'external_cwd':True,'checks':{}}
        try:
            base=f'http://127.0.0.1:{port}'
            for attempt in range(100):
                if process.poll() is not None:raise RuntimeError('Server exited: '+process.stdout.read().decode('utf-8',errors='replace'))
                try:
                    with urllib.request.urlopen(base+'/api/health',timeout=1) as response:health=json.load(response)
                    break
                except OSError:time.sleep(.1)
            else:raise TimeoutError('Startup did not become healthy')
            report['checks']['health']=bool(health['ok'] and pathlib.Path(health['data_root']).resolve()==pathlib.Path(directory).resolve())
            report['checks']['default_mode_explicit']=health['mock'] is True
            for route,marker in (('/','contextEvidence'),('/app.js','context_manifests'),('/api/bootstrap','books')):
                with urllib.request.urlopen(base+route,timeout=3) as response:text=response.read().decode('utf-8')
                report['checks'][route]=marker in text
            report['status']='PASS' if all(report['checks'].values()) else 'FAIL'
        finally:
            process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
            process.stdout.close()
    out=root/'reports'/'portable-smoke.json';out.parent.mkdir(exist_ok=True);out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False));return 0 if report['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
