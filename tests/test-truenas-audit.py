#!/usr/bin/env python3
"""Unit tests for midclt output parsing; never executes the guest audit body."""
import ast
import json
from pathlib import Path

source=Path(__file__).resolve().parents[1]/'scripts'/'truenas-audit-identity.py'
tree=ast.parse(source.read_text())
api=next(node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name=='api')
module=ast.Module(body=[api],type_ignores=[])
for text,expected in [('False',False),('True',True),('None',None),('false',False),('true',True),('null',None),('[{"id":1}]',[{'id':1}])]:
    env={'json':json,'cmd':lambda args,t=text:t}
    exec(compile(module,str(source),'exec'),env)
    actual=env['api']('user.has_local_administrator_set_up')
    assert actual==expected,(text,actual,expected)
print('TEST_TRUENAS_AUDIT_OK')
