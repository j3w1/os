"""Optional native DEV databases: explicit initialization; no cloud or production changes."""
import argparse,os,socket
from ce_core import DEV_HOST, OWNER,STATE,atomic,capture,require_host,run,uidgid,user_dir,take_apply
from ce_dev.style import echo
from ce_manage import managed_write,confirm
BASE=STATE

def unit(engine,d):
    exe=f'/usr/bin/postgres -D {d}/data' if engine=='postgresql' else f'/usr/bin/mariadbd --defaults-file={d}/my.cnf'
    return f'''[Unit]
Description=CE native {engine} DEVELOPMENT database
After=network.target
RequiresMountsFor=/home
[Service]
User={OWNER}
Group={OWNER}
Type=simple
Slice=ce-workloads.slice
ExecStart={exe}
KillSignal=SIGINT
TimeoutStopSec=120
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={d}
UMask=0077
[Install]
WantedBy=multi-user.target
'''

def main(argv=None):
    p=argparse.ArgumentParser(prog='omctl host db',description=__doc__);p.add_argument('engine',choices=['postgresql','mariadb']);p.add_argument('action',choices=['setup','status']);argv,applied=take_apply(argv);a=p.parse_args(argv);a.apply=applied
    require_host(DEV_HOST,root=a.apply)
    d=BASE/a.engine;service='ce-'+a.engine+'-dev.service';port=5432 if a.engine=='postgresql' else 3306
    if a.action=='status':
        rc,out=capture(['systemctl','show',service,'-p','LoadState','-p','ActiveState','-p','MainPID']);echo(out);echo('Data: '+str(d));return 0 if rc==0 else 1
    echo(f'PLAN: native {a.engine}, loopback port {port}, data {d}. Not Neon or DigitalOcean.')
    if not a.apply:return 0
    if capture(['systemctl','is-active',service])[0]==0:raise ValueError('Database already running. Setup will not rewrite a running service; use its status command.')
    rc,fs=capture(['findmnt','-n','-o','TARGET','--mountpoint','/home'])
    if rc or fs!='/home':raise ValueError('Dedicated /home mount is required.')
    if d.is_symlink():raise ValueError('Refusing database directory symlink.')
    if (d/'data').exists():raise ValueError('Existing database data is preserved. Do not rerun initialization; inspect its version and use systemctl start on the existing reviewed service.')
    with socket.socket() as sock:
        try:sock.bind(('127.0.0.1',port))
        except OSError:raise ValueError(f'Port {port} already in use; resolve the conflict before initialization.')
    exe='postgres' if a.engine=='postgresql' else 'mariadbd'
    if not __import__('shutil').which(exe):
        raise ValueError('Install the native package using a reviewed full pacman -Syu --needed '+('postgresql' if a.engine=='postgresql' else 'mariadb')+' transaction, then retry. No data changed.')
    confirm('Initialize a NEW development-only cluster and enable its service?', 'INIT-'+a.engine.upper())
    user_dir(d)
    if a.engine=='postgresql':
        user_dir(d/'socket')
        run(['runuser','-u',OWNER,'--','initdb','-D',str(d/'data'),'--encoding=UTF8','--locale=C.UTF-8','--auth-local=peer','--auth-host=scram-sha-256'],timeout=300)
        cfg=d/'data/postgresql.conf'
        with cfg.open('a') as f:f.write(f"\nlisten_addresses = '127.0.0.1'\nport = 5432\nunix_socket_directories = '{d}/socket'\nmax_connections = 100\nshared_buffers = '1GB'\n")
    else:
        run(['mariadb-install-db', '--user=' + OWNER, '--basedir=/usr', '--datadir=' + str(d/'data'),
             '--auth-root-authentication-method=socket', '--auth-root-socket-user=' + OWNER], timeout=300)
        atomic(d/'my.cnf',f'[mariadbd]\ndatadir={d}/data\nsocket={d}/mariadb.sock\npid-file={d}/mariadb.pid\nbind-address=127.0.0.1\nport=3306\nskip-name-resolve\nmax_connections=100\ninnodb_buffer_pool_size=1G\nlog-error={d}/error.log\n',0o600)
        os.chown(d/'my.cnf',*uidgid())
    managed_write('/etc/systemd/system/'+service,unit(a.engine,d))
    run(['systemctl','daemon-reload']);run(['systemctl','enable','--now',service])
    echo('Initialized. Create separate per-project roles/databases; do not reuse production credentials. No database password has been generated or printed.')
    if a.engine=='postgresql':echo(f'Owner terminal: psql -h {d}/socket -d postgres; use \\password {OWNER} at the psql prompt when needed.')
    else:echo(f'Owner terminal: mariadb --socket={d}/mariadb.sock -u root')
    return 0
