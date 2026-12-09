"""School-only capture with PAC, keeping all other traffic on the existing proxy (or direct if none)."""
import json,signal,socket,subprocess,threading,time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from capture_login_runner import settings
ROOT=Path(__file__).resolve().parent

def pac_script(host,port):
 upstream=json.dumps('DIRECT') if host is None else json.dumps('PROXY '+host+':'+str(port))
 return 'function FindProxyForURL(url,host){if(host.toLowerCase()==="lecture.tongji.edu.cn")return "PROXY 127.0.0.1:8080";return '+upstream+';}'

def restore_pac(previous):
 previous_url=previous.get('URL')
 try:
  if previous_url and previous_url!='(null)':
   subprocess.run(['networksetup','-setautoproxyurl','Wi-Fi',previous_url],check=True)
 finally:
  subprocess.run(['networksetup','-setautoproxystate','Wi-Fi','off'],check=True)

def refresh_school_dns(path):
 addresses={host:socket.gethostbyname(host) for host in ('lecture.tongji.edu.cn','iam.tongji.edu.cn')}
 from login_capture import private_write
 private_write(path,addresses)

def main():
 old={k:settings(k) for k in ('web','secureweb')}
 direct=old['web'].get('Enabled')!='Yes'
 if not direct and old['web']!=old['secureweb']:raise RuntimeError('Need matching existing proxies')
 raw=subprocess.check_output(['networksetup','-getautoproxyurl','Wi-Fi'],text=True)
 previous=dict(x.split(': ',1) for x in raw.splitlines() if ': ' in x)
 if previous.get('Enabled')!='No':raise RuntimeError('Existing PAC must not be overwritten')
 refresh_school_dns(ROOT/'login-dns.json')
 content=pac_script(None if direct else old['web']['Server'],old['web'].get('Port')).encode()
 class Handler(BaseHTTPRequestHandler):
  def do_GET(self):
   if self.path!='/gdjt.pac':self.send_error(404);return
   self.send_response(200);self.send_header('Content-Type','application/x-ns-proxy-autoconfig');self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(content)
  def log_message(self,*args):pass
 server=ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
 proc=subprocess.Popen(['mitmdump','-q','--listen-host','127.0.0.1','-p','8080','--mode','regular','--set',r'allow_hosts=^lecture\.tongji\.edu\.cn(?::443)?$','-s',str(ROOT/'login_capture.py')],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
 changed=False;ended=False;stop=ROOT/'login-capture-stop';stop.unlink(missing_ok=True)
 def terminate(*args):
  nonlocal ended
  ended=True
 signal.signal(signal.SIGTERM,terminate);signal.signal(signal.SIGINT,terminate)
 try:
  for _ in range(50):
   if proc.poll() is not None:raise RuntimeError('Capture failed')
   try:
    with socket.create_connection(('127.0.0.1',8080),timeout=.2):pass
    break
   except OSError:time.sleep(.1)
  else:raise RuntimeError('Listener failed')
  preflight=[(['--proxy','http://127.0.0.1:8080'],'https://lecture.tongji.edu.cn/','200')]
  if direct:preflight.append(([],'http://connect.rom.miui.com/generate_204','204'))
  else:preflight.append((['--proxy','http://'+old['web']['Server']+':'+str(old['web']['Port'])],'https://www.google.com/generate_204','204'))
  for proxy_args,url,expected in preflight:
   r=subprocess.run(['curl','--silent','--max-time','12']+proxy_args+['--output','/dev/null','--write-out','%{http_code}',url],text=True,capture_output=True)
   if r.returncode or r.stdout!=expected:raise RuntimeError('Connectivity preflight failed')
  changed=True
  subprocess.run(['networksetup','-setautoproxyurl','Wi-Fi',f'http://127.0.0.1:{server.server_port}/gdjt.pac'],check=True)
  subprocess.run(['networksetup','-setautoproxystate','Wi-Fi','on'],check=True)
  print('PAC_CAPTURE_READY: school direct capture; other domains '+('DIRECT' if direct else 'retain existing proxy'),flush=True)
  deadline=time.monotonic()+600
  while not ended and not stop.exists() and time.monotonic()<deadline and proc.poll() is None:time.sleep(1)
 finally:
  if changed:
   restore_pac(previous)
  proc.terminate()
  try:proc.wait(timeout=5)
  except subprocess.TimeoutExpired:proc.kill();proc.wait()
  server.shutdown()
  print('PAC_DISABLED_AND_ORIGINAL_PROXY_RETAINED',flush=True)
if __name__=='__main__':main()
