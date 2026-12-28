"""`projects create` and `projects clone`: a GitHub repository and its canonical checkout.

Both run as j3w1, never as root: GitHub authentication, the Git identity and the
checkout all belong to the owner. The one privileged step, registering the name,
goes through the installed root-owned entry point with `sudo -n`, so the registry
lock, the workspace contract and the rollback of `projects add` apply unchanged.
A source checkout is never run under sudo: it is writable by the account asking.

A plan changes nothing. It runs the same read-only preflight the apply runs, and
the apply runs it again under the lock before its first change. A lookup that
failed is never read as absence: a remote that cannot be proved missing is not
created, and one that cannot be proved present is not cloned.

Git, gh and ssh never ask a question: their input is closed and every prompt
path fails at once, so a missing credential or an unknown host key is a reported
failure, never a prompt hidden behind the console.

A failure stops at the step that failed and keeps everything already done. Nothing
is deleted automatically; the failed step says what is left and how to finish.
Output is the same payload in text or --json:
{action, repo, visibility, initialize, remote, path, steps, status, activation_pending}.

Once the apply's preflight has passed, the same payload is kept as a progress record,
one file per attempt under the CE reports folder: written before each change and
again after its result, so a failure, Ctrl-C or a killed process leaves its last known
stage behind. It is a diagnostic record, not a resume point. A record that cannot be
written before the first change refuses the apply. Ctrl-C reports the interrupted step
as failed with an unknown result, never as undone, and exits 130.
"""
import argparse,json,os,re,secrets,subprocess,sys
import om_context
import om_core as c
import om_projects as projects
import om_settings

GITHUB_OWNER=c.GITHUB_USER
VISIBILITIES=('private','public')
INITIALIZE=('readme','empty')
PLANNED,COMPLETE,FAILED='planned','complete','failed'
WORK=('register','init','readme','create-remote','push','clone','verify')
OK,FAIL,PLAN,SKIP,NOT_RUN='ok','failed','planned','skipped','not-run'
# Only in a progress record: the overall status and the step that had started when it was written.
RUNNING='running'
ACTIVATE='sudo omctl host orca restart apply'
# gh prints this, and only this, when the account really has no such repository.
ABSENT=re.compile(r'Could not resolve to a Repository')

LABELS={
    'owner':'Owner and host',
    'github':'GitHub signed in as '+GITHUB_OWNER,
    'git-identity':'Git author identity',
    'local':'Name, local paths and policy',
    'remote-free':'Remote name is free',
    'remote-exists':'Remote repository exists',
    'sudo':'Registration authority',
    'register':'Register the project',
    'init':'Initialise Git on main',
    'readme':'Commit a minimal README',
    'create-remote':'Create the GitHub repository',
    'push':'Push main to origin',
    'clone':'Clone into the canonical checkout',
    'verify':'Verify remote and checkout',
}


def stages(action,initialize='readme'):
    """The named steps an action runs, in order, before anything is known about them."""
    pre=['owner','github']+(['git-identity'] if action=='create' and initialize=='readme' else [])
    pre+=['local','remote-free' if action=='create' else 'remote-exists','sudo']
    work=(['register','init','readme','create-remote','push','verify'] if action=='create'
          else ['register','clone','verify'])
    return [{'id':x,'label':LABELS[x]} for x in pre+work]


def _clean(text,lines=6,limit=600):
    """The tail of a tool's output, secrets and colour removed, bounded."""
    from om_redact import sanitize
    kept=[x.strip() for x in sanitize(str(text))[0].splitlines() if x.strip()][-lines:]
    out=' | '.join(kept)
    return out if len(out)<=limit else '...'+out[-limit:]


def root_of(repo):
    return c.HOME/'dev'/repo


def remote_name(repo):
    return GITHUB_OWNER+'/'+repo


def _url(repo):
    return 'https://github.com/'+remote_name(repo)+'.git'


def origin_matches(url,repo):
    """True for the configured owner's GitHub HTTPS or SSH spelling, nothing looser."""
    tail=re.escape(remote_name(repo))+r'(?:\.git)?/?\Z'
    return bool(re.match(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)'+tail,url.strip()))


def owned_project_folder(repo, folder):
    """Prove the registered checkout and, for a task, both sides of its Git link."""
    import pathlib
    from om_manage import read_regular_stable

    def read(path, limit=4096):
        return read_regular_stable(path, max_bytes=limit, require_single_link=True)[1]

    def linked():
        if not cloned(root) or root.resolve(strict=True) != root or folder.resolve(strict=True) != folder:
            return False
        if folder == root:
            return True
        if folder.parent != c.HOME/'worktrees'/repo or not c.SLUG.fullmatch(folder.name):
            return False
        marker = folder/'.git'
        line = read(marker)
        if not line or not line.startswith(b'gitdir: '):
            return False
        admin = pathlib.Path(os.fsdecode(line[8:].removesuffix(b'\n')))
        return (admin.parent == root/'.git/worktrees' and admin.name not in ('.', '..')
                and read(admin/'commondir') == b'../..\n'
                and read(admin/'gitdir') == os.fsencode(marker) + b'\n'
                and bool(read(admin/'HEAD')))

    try:
        if not isinstance(repo, str) or not c.REPO.fullmatch(repo):
            return False
        root, folder = root_of(repo), pathlib.Path(folder)
        if not linked() or repo not in c.config()['repos']:
            return False
        config = root/'.git/config'
        raw = read(config, 256 * 1024)
        if not raw:
            return False
        # Parse only the captured file. No checkout commands, hooks or includes.
        parsed = subprocess.run(['/usr/bin/git', 'config', '--file', '-', '--no-includes', '--null', '--list'],
                                input=raw, capture_output=True, cwd=c.HOME, timeout=5,
                                env={'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'})
        if parsed.returncode:
            return False
        entries = [line.partition('\n') for line in parsed.stdout.decode().split('\0') if line]
        if any(key.startswith(('include.', 'includeif.', 'url.')) or key in ('core.worktree', 'extensions.worktreeconfig')
               for key, _, _ in entries):
            return False
        origins = [value for key, _, value in entries if key == 'remote.origin.url']
        if len(origins) != 1 or origins[0] != origins[0].strip() or not origin_matches(origins[0], repo):
            return False
        # A transferred repository can still resolve at the old URL. Standing launches
        # can be prepared by root, so use the owner's GitHub identity in either case.
        cmd = ['env', 'GH_HOST=github.com', 'GH_PROMPT_DISABLED=1',
               'gh', 'repo', 'view', remote_name(repo), '--json', 'nameWithOwner']
        status, output = c.capture(c.as_owner(cmd), timeout=5, stdin=subprocess.DEVNULL)
        remote = json.loads(output) if not status else None
        return (isinstance(remote, dict) and remote.get('nameWithOwner') == remote_name(repo)
                and linked() and read(config, 256 * 1024) == raw and repo in c.config()['repos'])
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.TimeoutExpired):
        return False


# ---------- read-only probes ----------

def _owner():
    c.require_owner('omctl projects')
    c.require_host(c.HOSTS['dev'],root=False)
    if om_context.inspect(os.getpid()).get('no_new_privileges') != 0:
        raise ValueError('Project creation and cloning need an owner shell outside Orca or a coding sandbox.')
    return om_settings.core_snapshot()['linux_user'] + ' on ' + c.HOSTS['dev']


# Every prompt path Git, gh and ssh have, closed. With stdin closed as well, a missing
# credential, a passphrase or an unknown host key fails the command instead of waiting.
NONINTERACTIVE=('GIT_TERMINAL_PROMPT=0','GIT_ASKPASS=/bin/false','SSH_ASKPASS=/bin/false',
                'GIT_SSH_COMMAND=ssh -o BatchMode=yes -o StrictHostKeyChecking=yes')


def _quiet(args, timeout=20):
    return c.capture(['env',*NONINTERACTIVE,*args],timeout=timeout,stdin=subprocess.DEVNULL)


def _gh(*args, timeout=30):
    # An owner may use enterprise GitHub elsewhere. This fixed-machine flow
    # creates on github.com regardless of the shell's default GH_HOST.
    return _quiet(['GH_HOST=github.com','GH_PROMPT_DISABLED=1','gh',*args],timeout=timeout)


def _github():
    rc,out=_gh('api','user','--jq','.login')
    login=out.strip().splitlines()[-1].strip() if out.strip() else ''
    if rc: raise ValueError('Cannot verify the GitHub sign-in: '+_clean(out)+'. Sign in with: omctl auth login github')
    if login!=GITHUB_OWNER: raise ValueError('GitHub CLI is signed in as '+(login or 'nobody')+', not '+GITHUB_OWNER+'.')
    return 'gh api user answers '+login


def _git_identity():
    found={}
    for key in ('user.name','user.email'):
        rc,out=_quiet(['git','config','--get',key])
        if rc or not out.strip(): raise ValueError('Git '+key+' is not set; the README commit needs an author. Set it with: git config --global '+key+' VALUE')
        found[key]=out.strip().splitlines()[-1]
    return 'commits as '+found['user.name']


def remote_state(repo):
    """('present', details) | ('absent', None) | ('unknown', why). Only gh's own words mean absent."""
    if repo.endswith('.wiki'):
        # A wiki has no repository API. ls-remote proves one exists; its failure proves nothing.
        rc,out=_quiet(['git','ls-remote','--heads',_url(repo)],timeout=60)
        if rc: return 'unknown',_clean(out) or 'git ls-remote failed'
        base=remote_state(repo[:-len('.wiki')])
        return ('present',{'name':repo,'visibility':(base[1] or {}).get('visibility')}) if base[0]=='present' else base
    rc,out=_gh('repo','view',remote_name(repo),'--json','name,visibility')
    if rc==0:
        try: data=json.loads(out[out.index('{'):])
        except ValueError: return 'unknown','unreadable answer from gh repo view'
        if not isinstance(data,dict): return 'unknown','unexpected answer from gh repo view'
        return 'present',{'name':data.get('name'),'visibility':str(data.get('visibility') or '').lower() or None}
    if ABSENT.search(out): return 'absent',None
    return 'unknown',_clean(out) or 'gh repo view failed'


def _named(ctx):
    if ctx.get('invalid'): raise ValueError('Not looked up: '+ctx['invalid'])


def _remote_free(repo,ctx):
    _named(ctx)
    state,info=remote_state(repo)
    if state=='absent': return remote_name(repo)+' does not exist yet'
    if state=='present': raise ValueError(remote_name(repo)+' already exists on GitHub; nothing is created over it. Use: omctl projects clone '+repo)
    raise ValueError('Cannot prove '+remote_name(repo)+' is absent ('+info+'). A failed lookup is not absence; nothing will be created.')


def _remote_exists(repo,ctx):
    _named(ctx)
    state,info=remote_state(repo)
    if state=='present':
        if info.get('name') not in (None,repo): raise ValueError('GitHub names this repository '+str(info['name'])+'; use that exact name.')
        ctx['visibility']=info.get('visibility')
        return remote_name(repo)+' exists'+(' ('+ctx['visibility']+')' if ctx['visibility'] else '')
    if state=='absent': raise ValueError(remote_name(repo)+' does not exist on GitHub. Create it with: omctl projects create '+repo+' --private')
    raise ValueError('Cannot prove '+remote_name(repo)+' exists ('+info+'); nothing will be cloned.')


def _name(action,repo):
    c.name(repo,c.REPO)
    if action=='create' and repo.endswith(('.wiki','.git')):
        raise ValueError('A new repository name cannot end in .wiki or .git.')


def _local(action,repo,ctx):
    if ctx.get('invalid'): raise ValueError(ctx['invalid'])
    cfg=c.config()
    if repo in cfg['repos']:
        states=[projects._root_state(p)[0] for p in projects.directories(repo)]
        if states[0]=='nonempty': raise ValueError(str(root_of(repo))+' already holds data; nothing is written over it. Inspect it with: omctl projects list')
        if states!=['empty','empty']:
            raise ValueError('Registered roots are not both present and empty ('+', '.join(str(p)+': '+s for p,s in zip(projects.directories(repo),states))+'). Inspect with: omctl projects check')
        ctx['register']=False
        return 'registered; '+str(root_of(repo))+' is empty'
    change=projects.plan('add-repo',repo,cfg)
    if change.get('suggestions'):
        raise ValueError('Similar registered names: '+', '.join(change['suggestions'])+'. If '+repo+' is really new, register it first with: sudo omctl projects add '+repo+' --allow-similar apply')
    import om_project_contract as contract
    blocked=contract.blockers(contract.inspect(dropins=projects.DROPINS),contract.REGISTRY_MUTATION)
    if blocked: raise ValueError('The project contract blocks registration: '+'; '.join(f.id+': '+f.detail for f in blocked)+'. Inspect with: omctl projects check')
    ctx['register']=True
    return 'not registered; '+str(root_of(repo))+' and its task root are free'


def _sudo():
    if not c.ENTRY.is_file(): raise ValueError('The installed entry point '+str(c.ENTRY)+' is missing; install the release first.')
    rc,out=c.capture(['sudo','-n','true'],timeout=10)
    if rc: raise ValueError('sudo -n is refused here ('+_clean(out,lines=1)+'). Registration needs an owner shell: run sudo -v in this terminal, then repeat.')
    return 'sudo -n available for '+str(c.ENTRY)


def preflight(action,repo,initialize,ctx):
    """Every read-only check, each reported; none stops the others."""
    steps=[]
    try: _name(action,repo)
    except ValueError as exc: ctx['invalid']=str(exc)
    def check(sid,fn):
        try: steps.append(_step(sid,OK,fn()))
        except (ValueError,OSError) as exc: steps.append(_step(sid,FAIL,_clean(exc,lines=12,limit=900)))
    check('owner',_owner)
    check('github',_github)
    if action=='create' and initialize=='readme': check('git-identity',_git_identity)
    check('local',lambda:_local(action,repo,ctx))
    if action=='create': check('remote-free',lambda:_remote_free(repo,ctx))
    else: check('remote-exists',lambda:_remote_exists(repo,ctx))
    if ctx.get('register') is False: steps.append(_step('sudo',SKIP,'already registered; no root step'))
    else: check('sudo',_sudo)
    return steps


def _step(sid,status,detail=''):
    return {'id':sid,'label':LABELS[sid],'status':status,'detail':detail}


# ---------- mutation steps ----------

def _git(repo,*args,timeout=60):
    return _quiet(['git','-C',str(root_of(repo)),*args],timeout=timeout)


def _must(rc_out,what):
    rc,out=rc_out
    if rc: raise ValueError(what+' failed: '+_clean(out))
    return out


def do_register(repo):
    _must(c.capture(['sudo','-n',str(c.ENTRY),'projects','add',repo,'apply'],timeout=120),'projects add')
    if repo not in c.config()['repos']: raise ValueError('projects add returned but '+repo+' is not in the registry.')
    if projects._root_state(root_of(repo))[0]!='empty': raise ValueError(str(root_of(repo))+' is not an empty directory after registration.')
    return 'registered; '+str(root_of(repo))+' created'


def do_init(repo):
    _must(_git(repo,'init','--quiet','--initial-branch=main'),'git init')
    return 'empty repository on main'


def do_readme(repo):
    path=root_of(repo)/'README.md'
    if path.exists() or path.is_symlink(): raise ValueError(str(path)+' appeared before the commit; not overwritten.')
    path.write_text('# '+repo+'\n')
    _must(_git(repo,'add','--','README.md'),'git add')
    _must(_git(repo,'commit','--quiet','-m','Initial commit'),'git commit')
    return 'README.md committed'


def do_create_remote(repo,visibility):
    _must(_gh('repo','create',remote_name(repo),'--'+visibility,'--source',str(root_of(repo)),'--remote','origin',timeout=120),'gh repo create')
    return remote_name(repo)+' created ('+visibility+'), origin set'


def do_push(repo):
    _must(_git(repo,'push','--quiet','-u','origin','main',timeout=300),'git push')
    return 'main pushed and tracking origin/main'


def do_clone(repo):
    root=str(root_of(repo))
    result=(_quiet(['git','clone','--quiet',_url(repo),root],timeout=1800) if repo.endswith('.wiki')
            else _gh('repo','clone',remote_name(repo),root,timeout=1800))
    _must(result,'project clone')
    return 'cloned into '+root


def _origin(repo):
    url=_must(_git(repo,'remote','get-url','origin'),'git remote get-url').strip().splitlines()[-1]
    if not origin_matches(url,repo): raise ValueError('origin is '+_clean(url)+', not '+remote_name(repo))


def verify_create(repo,visibility,initialize):
    state,info=remote_state(repo)
    if state!='present': raise ValueError('GitHub does not confirm '+remote_name(repo)+': '+str(info))
    if info.get('name') != repo: raise ValueError('GitHub returned a different repository name: '+str(info.get('name')))
    if info.get('visibility')!=visibility: raise ValueError('GitHub reports visibility '+str(info.get('visibility'))+', not '+visibility)
    _origin(repo)
    if initialize=='readme':
        head=c.object_id(_must(_git(repo,'rev-parse','--verify','HEAD'),'git rev-parse'))
        out=_must(_git(repo,'ls-remote','origin','refs/heads/main',timeout=60),'git ls-remote')
        if not head or head not in out.split(): raise ValueError('origin/main does not carry the local commit')
        return visibility+'; origin/main is '+head[:12]
    ref=_must(_git(repo,'symbolic-ref','HEAD'),'git symbolic-ref').strip().splitlines()[-1]
    if ref!='refs/heads/main': raise ValueError('HEAD is '+ref+', not refs/heads/main')
    return visibility+'; empty repository on main, origin set'


def verify_clone(repo):
    _origin(repo)
    rc,out=_git(repo,'rev-parse','--verify','HEAD')
    return 'origin set; HEAD '+(c.object_id(out)[:12] if not rc and c.object_id(out) else 'unborn (empty remote)')


RECOVERY={
    'register':'Nothing else changed. Fix the reason above and repeat the command.',
    'init':'The project is registered and {root} is kept as it is. Inspect it; if it is empty, repeat the command.',
    'readme':'{root} holds the initialised repository; nothing was deleted. Finish by hand or clear it yourself before repeating.',
    'create-remote':'{root} holds the local repository; nothing was deleted and no remote is known to exist. Check with gh repo view {remote}, then finish with: gh repo create {remote} --{visibility} --source {root} --remote origin',
    'push':'{remote} exists and {root} holds the commit; nothing was deleted. Finish with: git -C {root} push -u origin main',
    'clone':'The project is registered; {root} is kept as it is. If it is still empty, repeat the command.',
    'verify':'Every step ran and nothing was deleted, but the result did not verify. Inspect {root} and {remote} before using it.',
}


# ---------- orchestration ----------

def _payload(action,repo,visibility,initialize,steps,status,activation):
    return {'action':action,'repo':repo,'visibility':visibility,'initialize':initialize,
            'remote':remote_name(repo),'path':str(root_of(repo)),'steps':steps,'status':status,
            'activation_pending':activation}


def plan(action,repo,visibility=None,initialize=None):
    """Read-only. Status is planned only when every preflight check passed."""
    ctx={}
    steps=preflight(action,repo,initialize,ctx)
    failed=any(s['status']==FAIL for s in steps)
    for s in _work(action,repo,visibility,initialize,ctx):
        steps.append(_step(s[0],NOT_RUN if failed else (SKIP if s[1] is None else PLAN),'' if failed else (s[2] if s[1] is None else '')))
    if action=='clone': visibility=ctx.get('visibility')
    return _payload(action,repo,visibility,initialize,steps,FAILED if failed else PLANNED,bool(ctx.get('register')) and not failed)


def _work(action,repo,visibility,initialize,ctx):
    """(id, callable or None, why skipped) for each mutation, in order."""
    register=(lambda:do_register(repo)) if ctx.get('register') is not False else None
    out=[('register',register,'already registered')]
    if action=='create':
        out+=[('init',lambda:do_init(repo),''),
              ('readme',(lambda:do_readme(repo)) if initialize=='readme' else None,'--empty: no commit'),
              ('create-remote',lambda:do_create_remote(repo,visibility),''),
              ('push',(lambda:do_push(repo)) if initialize=='readme' else None,'--empty: nothing to push'),
              ('verify',lambda:verify_create(repo,visibility,initialize),'')]
    else:
        out+=[('clone',lambda:do_clone(repo),''),('verify',lambda:verify_clone(repo),'')]
    return out


def lock_path():
    return c.STATE/'projects.lock'


def reports_dir():
    """OS's own reports folder, derived from STATE so a test moves it with HOME."""
    return c.STATE/'reports'


class Interrupted(KeyboardInterrupt):
    """Ctrl-C during an apply, carrying the final payload that was recorded."""
    def __init__(self,result):
        super().__init__('interrupted')
        self.result=result


class Record:
    """One redacted progress file per apply attempt, owner-only, never overwritten by another."""

    def __init__(self,action,repo):
        folder=reports_dir()
        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
        stamp=c.iso_now().strftime('%Y%m%dT%H%M%SZ')
        self.path=folder/('project-'+action+'-'+repo+'-'+stamp+'-'+str(os.getpid())+'-'+secrets.token_hex(4)+'.json')
        os.close(os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600))
        self.error=None

    def save(self,payload):
        """Replace the record atomically; False, with the reason kept, when it could not be written."""
        from om_redact import sanitize,scrub_json
        # Step details already pass through _clean; the record scrubs them again, since it outlives the run.
        clean={**payload,'steps':[{**s,'detail':sanitize(str(s.get('detail') or ''))[0]} for s in payload['steps']]}
        try:
            c.atomic(self.path,json.dumps(scrub_json(clean),indent=2)+'\n',mode=0o600)
        except OSError as exc:
            self.error=_clean(exc,lines=1,limit=200)
            return False
        self.error=None
        return True

    def discard_unused(self):
        """Remove the reserved file when not one record reached it."""
        try:
            if self.path.stat().st_size==0: self.path.unlink()
        except OSError:
            pass


def _hint(sid,repo,visibility):
    return RECOVERY[sid].format(root=root_of(repo),remote=remote_name(repo),visibility=visibility)


def execute(action,repo,visibility=None,initialize=None):
    """Revalidate under the lock, then run each step; stop at the first failure and keep its state."""
    checked = plan(action,repo,visibility,initialize)
    if checked['status'] == FAILED:
        return checked
    path=lock_path()
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with c.lock(str(path)):
        ctx={}
        steps=preflight(action,repo,initialize,ctx)
        if action=='clone': visibility=ctx.get('visibility')
        work=_work(action,repo,visibility,initialize,ctx)
        if any(s['status']==FAIL for s in steps):
            # A refused preflight stays read-only: no record, no change.
            steps+=[_step(sid,NOT_RUN) for sid,_,_ in work]
            return _payload(action,repo,visibility,initialize,steps,FAILED,False)
        first=len(steps)
        steps+=[_step(sid,PLAN) if fn else _step(sid,SKIP,why) for sid,fn,why in work]
        done={'registered':False,'failed':False}
        def payload(status):
            return _payload(action,repo,visibility,initialize,steps,status,done['registered'])
        record=running=None
        try:
            try: record=Record(action,repo)
            except OSError as exc:
                raise ValueError('Cannot create a progress record in '+str(reports_dir())+' ('+_clean(exc,lines=1,limit=200)+'); nothing was changed.') from None
            if not record.save(payload(RUNNING)):
                record.discard_unused()
                raise ValueError('Cannot write the progress record '+str(record.path)+' ('+record.error+'); nothing was changed.')
            for i,(sid,fn,why) in enumerate(work,first):
                if done['failed']: steps[i]=_step(sid,NOT_RUN); continue
                if fn is None: continue
                hint=_hint(sid,repo,visibility)
                steps[i]=_step(sid,RUNNING,'started '+c.local_time(c.iso_now())+'. If this is the last record, '
                               'the process stopped during this step and its result is unknown. '+hint)
                if not record.save(payload(RUNNING)):
                    # Never change something the record cannot describe.
                    steps[i]=_step(sid,FAIL,'Not started: the progress record could not be written ('+record.error+'). '+hint)
                    done['failed']=True; continue
                running=i
                try:
                    steps[i]=_step(sid,OK,fn())
                    done['registered']|=sid=='register'
                except Exception as exc:
                    steps[i]=_step(sid,FAIL,_clean(exc,lines=8,limit=700)+' '+hint)
                    done['failed']=True
                running=None
                record.save(payload(RUNNING))
        except KeyboardInterrupt:
            if record is None: raise
            _interrupted(steps,first,running,repo,visibility)
            result=_finish(payload,record)
            raise Interrupted(result) from None
        return _finish(payload,record)


def _interrupted(steps,first,running,repo,visibility):
    """The step Ctrl-C landed in fails with an unknown result; the ones after it never ran."""
    at=running if running is not None else next(
        (i for i in range(first,len(steps)) if steps[i]['status'] in (PLAN,RUNNING)),None)
    if at is not None:
        sid=steps[at]['id']
        why=('Interrupted while this step was running; it may or may not have taken effect, and nothing was undone.'
             if at==running else 'Interrupted before this step started.')
        steps[at]=_step(sid,FAIL,why+' '+_hint(sid,repo,visibility))
    for i in range(first,len(steps)):
        if steps[i]['status'] in (PLAN,RUNNING): steps[i]=_step(steps[i]['id'],NOT_RUN)


def _finish(payload,record):
    """The final payload, written to the record; a failure's step names the record."""
    failed=any(s['status']==FAIL for s in payload(RUNNING)['steps'])
    result=payload(FAILED if failed else COMPLETE)
    where=next((s for s in result['steps'] if s['status']==FAIL and s['id'] in WORK),None)
    if where: where['detail']+=' Progress record: '+str(record.path)
    if not record.save(result):
        last=where or next((s for s in reversed(result['steps']) if s['status']==OK),None)
        if last: last['detail']+=' (The progress record '+str(record.path)+' could not be updated: '+record.error+'.)'
    return result


# ---------- command line ----------

GLYPH={OK:('✓','ok'),FAIL:('✕','error'),PLAN:('→','info'),SKIP:('–','muted'),NOT_RUN:('·','muted')}


ORCA_OWED='`omctl host orca repos apply`'


def orca_sync(repo):
    """#404: after a complete clone or create, add the checkout to Orca with `host orca repos`'s own apply. It never
    fails the registration: as root, with Orca stopped or on any error it says in one line that the command is owed."""
    if os.geteuid()==0:
        return 'Orca: '+ORCA_OWED+' is owed (run it as '+om_settings.core_snapshot()['linux_user']+', with Orca running).'
    try:
        import om_orca
        plan=om_orca.repos_apply()
    except Exception as exc:    # a stopped Orca, an unreadable answer or a refusal: the registration stays done
        return 'Orca: '+ORCA_OWED+' is owed ('+_clean(exc,lines=1,limit=160)+').'
    path=str(root_of(repo))
    if path in plan.get('added',[]):
        notice = plan.get('claude_notices', {}).get(path)
        return 'Orca: added '+path+'.'+(' '+notice if notice else '')
    return 'Orca: already lists '+path+'.' if path not in plan.get('add',[]) else 'Orca: '+ORCA_OWED+' is owed.'


def render(result,st=None):
    from omctl.style import PLAIN
    st=st or PLAIN
    head={'planned':'Plan','complete':'Done','failed':'Failed'}[result['status']]
    lines=[st.paint(head+': '+result['action']+' '+result['remote']+' -> '+result['path'],'heading')]
    extra=[x for x in (result['visibility'],result['initialize'] and 'with '+('README' if result['initialize']=='readme' else 'no commit')) if x]
    if extra: lines.append('  '+st.muted(', '.join(extra)))
    for s in result['steps']:
        glyph,role=GLYPH[s['status']]
        lines.append('  '+st.paint(glyph+' '+s['label'],role)+(st.muted(' — '+s['detail']) if s['detail'] else ''))
    if result['status']==PLANNED: lines+=['',st.status('next','Repeat with apply at the end to run these steps.')]
    if result.get('orca'):
        lines+=['',st.status('warn' if 'owed' in result['orca'] else 'ok',result['orca'])]
    if result['activation_pending']:
        lines+=['',st.status('warn','Running Orca sees the new project only after a drained restart, which ends live sessions: '+ACTIVATE+' (asks for DRAINED on a terminal).')]
    return '\n'.join(lines)


def _visibility(a,interactive):
    if a.private and a.public: raise ValueError('Choose one of --private or --public, not both.')
    if a.private or a.public: return 'private' if a.private else 'public'
    if not interactive:
        from omctl.model import Usage
        raise Usage('Choose the visibility: --private or --public','Example: omctl projects create '+a.repo+' --private')
    answer=input('Visibility for '+remote_name(a.repo)+' [private/public] (Enter = private): ').strip().lower()
    if answer in ('','private','public'): return answer or 'private'
    raise ValueError('Visibility must be private or public; nothing was changed.')


def cloned(path):
    """A finished clone: a real .git folder with HEAD and objects. Read from files only, so no git
    (and none of a worker-writable repository's configuration) runs to answer it."""
    git=path/'.git'
    return (git.is_dir() and not git.is_symlink() and (git/'HEAD').is_file() and (git/'objects').is_dir()
            and not path.is_symlink())


def clone_all(applied,as_json=False):
    """Every registered project whose checkout is still empty, one clone after another.

    A fresh machine registers its projects as empty folders; this is the one command that fills
    them all, os's own checkout included. A finished checkout is left exactly as it is;
    one that holds data but is not a finished clone is reported for you to inspect, never cloned
    over. Each clone is the ordinary `projects clone` plan or apply, so it keeps that command's
    preflight and records."""
    rows=[]
    try:
        for repo in c.config()['repos']:
            try: state=projects._root_state(root_of(repo))[0]
            except ValueError as exc:
                rows.append({'project':repo,'status':FAILED,'detail':str(exc)}); continue
            if state=='nonempty':
                if cloned(root_of(repo)):
                    rows.append({'project':repo,'status':SKIP,'detail':'already cloned; left as it is'})
                else:
                    rows.append({'project':repo,'status':FAILED,'detail':str(root_of(repo))+' holds data but is not a '
                                 'finished clone (an interrupted clone?); inspect it, nothing was written there'})
                continue
            try: result=(execute if applied else plan)('clone',repo,None,None)
            except Interrupted as exc:
                rows.append({'project':repo,'status':FAILED,'detail':'interrupted during its clone'})
                raise KeyboardInterrupt from exc
            failed=next((s for s in result['steps'] if s['status']==FAIL),None)
            rows.append({'project':repo,'status':result['status'],
                         'detail':(failed['id']+': '+failed.get('detail','')) if failed else ''})
    except KeyboardInterrupt:
        _print_all(rows,as_json); return 130
    _print_all(rows,as_json)
    return 2 if any(r['status']==FAILED for r in rows) else 0


def _print_all(rows,as_json):
    if as_json:
        from om_redact import scrub_json
        print(json.dumps(scrub_json({'projects':rows}),indent=2)); return
    from omctl.style import stdout
    st=stdout()
    words={SKIP:'already cloned',PLANNED:'would clone',COMPLETE:'cloned',FAILED:'failed'}
    for r in rows:
        print(st.status('ok' if r['status'] in (SKIP,COMPLETE,PLANNED) else 'error',
                        r['project']+': '+words.get(r['status'],r['status'])+(' ('+r['detail']+')' if r['detail'] and r['status']==FAILED else '')))
    if any(r['status']==PLANNED for r in rows):
        print(st.status('next','Repeat with apply at the end to clone them.'))


def main(argv=None):
    """`create NAME ...` or `clone NAME ...` or `clone --all`, with an optional trailing apply."""
    argv,applied=c.take_apply(argv)
    ap=argparse.ArgumentParser(prog='omctl projects',description=__doc__.split('\n\n')[0])
    sp=ap.add_subparsers(dest='action',required=True)
    a=sp.add_parser('create');a.add_argument('repo')
    a.add_argument('--private',action='store_true');a.add_argument('--public',action='store_true')
    a.add_argument('--empty',action='store_true');a.add_argument('--readme',action='store_true')
    a.add_argument('--json',action='store_true')
    a=sp.add_parser('clone');a.add_argument('repo',nargs='?');a.add_argument('--all',action='store_true')
    a.add_argument('--json',action='store_true')
    a=ap.parse_args(argv)
    if a.action=='clone':
        if a.all and a.repo: raise ValueError('Name one PROJECT or use --all, not both; nothing was changed.')
        if a.all: return clone_all(applied,a.json)
        if not a.repo: raise ValueError('Name a PROJECT, or use --all for every registered project; nothing was changed.')
    visibility=initialize=None
    if a.action=='create':
        if a.empty and a.readme: raise ValueError('Choose one of --empty or --readme, not both.')
        interactive = not a.json and sys.stdin.isatty() and sys.stdout.isatty()
        visibility=_visibility(a,interactive)
        initialize='empty' if a.empty else 'readme'
        if interactive and not (a.empty or a.readme):
            choice=input('Start with a README or an empty repository [readme/empty] (Enter = readme): ').strip().lower()
            if choice not in ('', 'readme', 'empty'):
                raise ValueError('Choose readme or empty; nothing was changed.')
            initialize=choice or 'readme'
    interrupted=False
    try:
        result=(execute if applied else plan)(a.action,a.repo,visibility,initialize)
    except Interrupted as exc:
        result,interrupted=exc.result,True
    if applied and not interrupted and result['status']==COMPLETE:
        result['orca']=orca_sync(a.repo)
        if result['orca'].startswith(('Orca: added ','Orca: already lists ')):
            result['activation_pending']=False    # Orca lists the checkout now; no restart is owed for it (#404)
    if a.json:
        from om_redact import scrub_json
        print(json.dumps(scrub_json(result),indent=2))
    else:
        from omctl.style import stdout
        print(render(result,stdout()))
    if interrupted: return 130
    if result['status']!=FAILED: return 0
    # A refused preflight changed nothing (3); a failed step may have kept state behind (2).
    return 2 if any(x['status']==FAIL and x['id'] in WORK for x in result['steps']) else 3
