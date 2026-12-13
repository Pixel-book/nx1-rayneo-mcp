"""NX1 with the three assistants, FlClash and RayNeo: reversible Doze/data-saver exemptions."""
import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import re
import subprocess

PACKAGES=('com.openai.chatgpt','com.google.android.apps.bard','com.google.android.googlequicksearchbox',
          'com.follow.clash','com.rayneo.venus.pub','io.seagull.nx1.display','com.danielealbano.androidremotecontrolmcp')
ROOT=Path(__file__).resolve().parent

class Device:
    def __init__(self):
        result=subprocess.run(['adb','devices'],capture_output=True,text=True,check=True,timeout=10)
        devices=[r.split()[0] for r in result.stdout.splitlines()[1:] if len(r.split())==2 and r.split()[1]=='device']
        if len(devices)!=1:raise RuntimeError('exactly_one_connected_device_required')
        self.serial=devices[0]
        if self.read('getprop','ro.product.model')!='NX1' or self.read('getprop','ro.product.manufacturer').upper()!='BLUEFOX':
            raise RuntimeError('expected_BLUEFOX_NX1')

    def read(self,*args):
        result=subprocess.run(['adb','-s',self.serial,'shell',*args],capture_output=True,encoding='utf8',errors='replace',timeout=15)
        if result.returncode or re.search(r'Exception|Error:|Permission denial',result.stdout+result.stderr,re.I):
            raise RuntimeError('device_command_failed_'+args[0])
        return result.stdout.strip()

    def state(self):
        packages={m[1]:int(m[2]) for m in re.finditer(r'(?m)^package:([A-Za-z0-9_.]+) uid:(\d+)$',
            self.read('pm','list','packages','-U','--user','0'))}
        rows=self.read('cmd','deviceidle','whitelist').splitlines()
        effective={r.split(',')[1] for r in rows if r.count(',')>=2}
        users={r.split(',')[1] for r in rows if r.startswith('user,')}
        allowed=set(map(int,re.findall(r'\d+',self.read('cmd','netpolicy','list','restrict-background-whitelist').partition(':')[2])))
        states={}
        for package in PACKAGES:
            if package not in packages:raise RuntimeError('expected_app_missing')
            uid=packages[package]
            if list(packages.values()).count(uid)!=1:raise RuntimeError('shared_uid_not_supported')
            states[package]={'uid':uid,'idle_effective_exempt':package in effective,
                             'idle_user_exempt':package in users,'data_saver_exempt':uid in allowed}
        return states

    def change(self,package,field,enabled,uid):
        if package not in PACKAGES or field not in ('idle_user_exempt','data_saver_exempt') or type(enabled)!=bool:
            raise RuntimeError('unsupported_mutation')
        if self.state()[package]['uid']!=uid:raise RuntimeError('package_uid_changed')
        if field=='idle_user_exempt':self.read('cmd','deviceidle','whitelist',('+' if enabled else '-')+package)
        else:self.read('cmd','netpolicy','add' if enabled else 'remove','restrict-background-whitelist',str(uid))

def save(path,data):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(data,indent=2),encoding='utf8')
    temporary.replace(path)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('inspect','apply','restore'))
    parser.add_argument('--snapshot',type=Path,default=ROOT/'background-before.json')
    args=parser.parse_args();device=Device();current=device.state()
    if args.action=='inspect':print(json.dumps(current));return
    if args.action=='apply':
        if args.snapshot.exists():
            snapshot=json.loads(args.snapshot.read_text('utf8'))
            if snapshot.get('state')=='applied' and current==snapshot.get('after'):
                print(json.dumps({'ok':True,'duplicate':True,'after':current}));return
            raise RuntimeError('existing_snapshot_requires_review')
        snapshot={'device':'BLUEFOX NX1','created_at_utc':datetime.now(timezone.utc).isoformat(),
                  'state':'prepared','before':current,'changes':[]}
        save(args.snapshot,snapshot)
        for package,before in current.items():
            for field in ('idle_user_exempt','data_saver_exempt'):
                # Already-effective system exemptions do not need a new user entry.
                if before[field] or field=='idle_user_exempt' and before['idle_effective_exempt']:continue
                live=device.state()[package]
                if live['uid']!=before['uid'] or live[field]!=before[field]:raise RuntimeError('state_changed_before_write')
                device.change(package,field,True,before['uid'])
                snapshot['changes'].append({'package':package,'field':field,'before':False,'after':True})
                save(args.snapshot,snapshot)
        after=device.state()
        for package,before in current.items():
            if after[package]['uid']!=before['uid'] or not after[package]['idle_effective_exempt'] or not after[package]['data_saver_exempt']:
                raise RuntimeError('readback_mismatch')
        snapshot.update(state='applied',after=after,verified_at_utc=datetime.now(timezone.utc).isoformat())
        save(args.snapshot,snapshot)
    else:
        snapshot=json.loads(args.snapshot.read_text('utf8'))
        if snapshot.get('device')!='BLUEFOX NX1' or set(snapshot.get('before',{}))!=set(PACKAGES):raise RuntimeError('invalid_snapshot')
        if snapshot.get('state')!='applied' or current!=snapshot.get('after'):raise RuntimeError('restore_compare_and_set_conflict')
        for change in reversed(snapshot['changes']):
            package=change['package'];before=snapshot['before'][package]
            device.change(package,change['field'],change['before'],before['uid'])
        after=device.state()
        if after!=snapshot['before']:raise RuntimeError('restore_readback_mismatch')
        snapshot.update(state='restored',restored_at_utc=datetime.now(timezone.utc).isoformat())
        save(args.snapshot,snapshot)
    receipt={'ok':True,'action':args.action,'at_utc':datetime.now(timezone.utc).isoformat(),
      'after':after,'change_count':len(snapshot['changes']),'restarted':False,'network_changed':False,
      'global_power_memory_or_thermal_settings_changed':False,'original_values_saved':True}
    save(ROOT/('background-'+args.action+'-receipt.json'),receipt)
    print(json.dumps(receipt))

if __name__=='__main__':main()
