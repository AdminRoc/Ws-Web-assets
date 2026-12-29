import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const code = readFileSync(new URL('../.github/workflows/notify-on-failure.yml', import.meta.url), 'utf8').split('script: |')[1];
const run = new (Object.getPrototypeOf(async()=>{}).constructor)('github','context',code);
for (const name of ['Watch browse.wf glyphs','Watch game titles']) {
  test(name+' reuses the incident, verifies assignment and never reopens on partial inventory', async()=>{
    const owner='example';
    const context={repo:{owner,repo:'example'},payload:{workflow_run:{name,event:'schedule',head_branch:'main'}}};
    const issue={number:4,title:'⚠️ 定时任务失败：'+name,assignees:[]};
    let reads=0,writes=0, inventory=[issue];
    const issues={
      listForRepo:async()=>({data:inventory}),
      addAssignees:async args=>{assert.equal(args.issue_number,4);writes++;},
      get:async()=>{reads++;return {data:issue};}
    };
    const invoke=()=>run({rest:{issues}},context);
    await assert.rejects(invoke,/Assignment/);
    issues.addAssignees=async()=>{writes++;issue.assignees=[{login:owner}]};
    await invoke();await invoke();
    assert.equal(reads,2);assert.equal(writes,2);
    inventory=Array(100).fill({title:'other'});
    await assert.rejects(invoke,/Incomplete/);
  });
}
