#!/usr/bin/env python3
"""Read-only TrueNAS clone identity evidence: no passwords/private key output."""
import hashlib,json,pathlib,sqlite3,subprocess,datetime,os

def cmd(args,optional=False):
    p=subprocess.run(args,capture_output=True,text=True,timeout=90)
    if p.returncode and not optional:raise RuntimeError('Command failed: '+args[0]+': '+p.stderr[:300])
    return p.stdout.strip()
def api(name):
    value=cmd(['midclt','call',name])
    if value in ('True','False','None'):
        return {'True':True,'False':False,'None':None}[value]
    return json.loads(value)
def sha(b):return hashlib.sha256(b).hexdigest()
p=pathlib.Path('/etc/machine-id')
r={'utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'version':cmd(['midclt','call','system.version']),'boot_id':pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip(),'machine_id':p.read_text().strip(),'hostid_sha256':sha(pathlib.Path('/etc/hostid').read_bytes()),'smbios_uuid':pathlib.Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower(),'pool_guid':cmd(['zpool','get','-H','-o','value','guid','boot-pool']),'pool_health':cmd(['zpool','get','-H','-o','value','health','boot-pool']),'pools':cmd(['zpool','list','-H','-o','name']).splitlines(),'first_boot_pending':pathlib.Path('/data/first-boot').exists(),'ssh_fingerprints':{},'ui_certificate_fingerprints':[],'network':cmd(['ip','-brief','address']),'middleware_active':cmd(['systemctl','is-active','middlewared'])}
for f in sorted(pathlib.Path('/etc/ssh').glob('ssh_host_*_key.pub')):
    text=cmd(['ssh-keygen','-lf',str(f),'-E','sha256'])
    r['ssh_fingerprints'][f.name]=text.split()[1]
certificates=api('certificate.query')
for c in certificates:
    pem=c.get('certificate')
    if pem:
        x=subprocess.run(['openssl','x509','-noout','-fingerprint','-sha256'],input=pem,text=True,capture_output=True,check=True)
        r['ui_certificate_fingerprints'].append(x.stdout.strip().split('=',1)[-1])
try:r['administrator_configured']=api('user.has_local_administrator_set_up')
except Exception:r['administrator_configured']=None
con=sqlite3.connect('file:/data/freenas-v1.db?mode=ro',uri=True)
con.execute('PRAGMA query_only=ON')
def scalar(sql):return con.execute(sql).fetchone()[0]
r['non_builtin_users']=scalar('SELECT count(*) FROM account_bsdusers WHERE COALESCE(bsdusr_builtin,0)=0')
r['root_password_configured']=bool(scalar("SELECT count(*) FROM account_bsdusers WHERE bsdusr_uid=0 AND COALESCE(bsdusr_unixhash,'') NOT IN ('','*','!')"))
r['api_key_count']=scalar('SELECT count(*) FROM account_api_key') if scalar("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='account_api_key'") else 0
r['ssh_service_enabled']=bool(scalar("SELECT count(*) FROM services_services WHERE srv_service='ssh' AND srv_enable=1"))
r['sharing_counts']={}
for row in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'sharing_%'"):
    table=row[0]
    r['sharing_counts'][table]=scalar('SELECT count(*) FROM "'+table+'"')
con.close()
r['valid_machine_id']=len(r['machine_id'])==32 and all(x in '0123456789abcdef' for x in r['machine_id'])
r['no_data_pool']=r['pools']==['boot-pool']
r['no_credentials']=r['non_builtin_users']==0 and not r['root_password_configured'] and r['api_key_count']==0
r['pwenc_seed_present']=pathlib.Path('/data/pwenc_secret').is_file()
r['pwenc_seed_sha256']=sha(pathlib.Path('/data/pwenc_secret').read_bytes()) if r['pwenc_seed_present'] else None
r['pwenc_seed_valid_size']=pathlib.Path('/data/pwenc_secret').stat().st_size==32 if r['pwenc_seed_present'] else False
r['no_shares']=all(v==0 for v in r['sharing_counts'].values())
r['mac_addresses']={p.parent.name:p.read_text().strip() for p in sorted(pathlib.Path('/sys/class/net').glob('*/address')) if p.parent.name!='lo'}
r['boot_valid']=r['middleware_active']=='active' and r['pool_health']=='ONLINE' and r['valid_machine_id'] and not r['first_boot_pending']
print('MANUS_AUDIT_BEGIN')
print(json.dumps(r,sort_keys=True))
print('MANUS_AUDIT_END')
