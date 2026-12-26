"""Windows SSH source checks and portable PowerShell behavior (mocked Windows)."""
import os
import shutil
import subprocess
import unittest

import support
from support import ROOT


class WindowsSSHTests(unittest.TestCase):
    def test_all_effective_security_and_transaction_checks_remain_present(self):
        client = (ROOT/'machines/windows/Configure-WorkstationSSHClient.ps1').read_text()
        server = (ROOT/'machines/windows/Enable-WorkstationSSHServer.ps1').read_text()
        for text in (client, server):
            self.assertIn('ReparsePoint', text)
            self.assertIn('GetAccessRules', text)
            self.assertIn('100', text)
            self.assertIn("[switch]$Apply", text)
        self.assertIn('Get-ClientPinFingerprint', client)
        self.assertIn('Private key and public sidecar do not match', client)
        self.assertIn('Assert-ClientEffective', client)
        self.assertIn("@('-T','-f',$File,'-C',$Context)", server)
        self.assertIn('Assert-ServerFirewallRule', server)
        self.assertIn('OwningProcess -ne $Service.ProcessId', server)
        self.assertIn("@($Dependencies)+@('Tailscale')", server)
        self.assertIn("'delayed-auto'", server)
        self.assertIn('Set-ServerRecovery $Recovery', server)
        self.assertIn('journal.json', server)
        self.assertNotIn('Add-WindowsCapability', server)
        self.assertNotIn('ssh-keygen -A', server)

    def test_candidate_creation_never_uses_default_permissions_or_repairs_after_writing(self):
        client = (ROOT/'machines/windows/Configure-WorkstationSSHClient.ps1').read_text()
        self.assertNotIn('[IO.File]::WriteAllText', client)
        self.assertNotIn('Set-Acl', client)
        self.assertNotIn('::SetAccessControl', client)
        self.assertIn('[IO.FileSystemAclExtensions]::Create', client)
        self.assertIn('[IO.FileMode]::CreateNew', client)
        self.assertEqual(client.count('Write-ClientCandidate $Candidate $Proposed'), 2)

    def test_powershell_behavior_with_real_ssh_config_evaluation(self):
        pwsh = os.environ.get('CE_PWSH') or shutil.which('pwsh')
        if not pwsh:
            self.skipTest('pwsh unavailable; Windows SSH behavior not executed (set CE_PWSH)')
        if not shutil.which('ssh'):
            self.skipTest('OpenSSH client unavailable for offline ssh -G checks')
        result = subprocess.run([pwsh, '-NoProfile', '-File',
                                 str(ROOT/'tests/windows/ssh-regressions.ps1'),
                                 '-Repository', str(ROOT)], capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout+'\n'+result.stderr)
        self.assertIn('mocked Windows; real ssh -G; no native/reboot acceptance', result.stdout)
        self.assertIn('Ancestor boundary states passed:', result.stdout)
        self.assertIn('Generated-file inheritance states passed:', result.stdout)
        self.assertIn('Protected initial descriptor states passed:', result.stdout)


if __name__ == '__main__':
    unittest.main()
