import { execFileSync } from 'node:child_process';
import { join } from 'node:path';
import { REPO_ROOT } from './harness.mjs';

export function projectBoardFixture(input, code) {
  const script = `
import json, sys
sys.path.insert(0, ${JSON.stringify(join(REPO_ROOT, 'kit', 'lib'))})
fixture = json.load(sys.stdin)
${code}
print(json.dumps(result))
`;
  return JSON.parse(execFileSync('python3', ['-IB', '-c', script], {
    input: JSON.stringify(input), encoding: 'utf8',
  }));
}

export function projectNow(board, now) {
  return projectBoardFixture({ board, now }, `
from om_work import projection
from om_work.board import REPLY_BYTES

result = projection._build_fitted_now(fixture['board'], fixture['now'], budget=REPLY_BYTES)
`);
}
