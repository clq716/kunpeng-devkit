"""Bind model-selected operands at the execution sites of frozen template instances."""

from collections import defaultdict, deque
import json
import re

from plan9_workspace import WorkspaceError

SITE = re.compile(r'^(\s*)//\s*BLOCK:\s*([A-Za-z_]\w*)\s*(\{.*\})?\s*$')
UNKNOWN = {'bindings', 'conditions_checked', 'live_registers', 'live_flags'}


def plan_slots(function, order, inventory):
    templates = {item['id']: item for item in inventory['reusable_blocks']}
    queues = defaultdict(deque)
    for category in ('blocks', 'mappings'):
        for row in function['resources'][category]:
            if row['status'] == 'use':
                key = row.get('block_id',row['id'])
                queues[key].append(row)
    slots = []
    for key in order:
        if not queues[key] or key not in templates:
            raise WorkspaceError(f'No inspected source binding for planned block {key}')
        row = queues[key].popleft()
        lines = row['source_lines']
        asset = templates[key]
        slot = {'id': 's'+str(lines[0])+'_'+key.replace('-','_'), 'template_id': key,
                'source': {'source_lines': lines}, 'source_forms': row['source_forms'],
                'parameters': asset['parameters'], 'inputs': asset['inputs'], 'outputs': asset['outputs'],
                'clobbers': asset['clobbers'], 'flags': asset['flags'], 'conditions': asset['conditions']}
        slots.append(slot)
    if len({s['id'] for s in slots}) != len(slots) or any(queues.values()):
        raise WorkspaceError('Ambiguous source bindings in the sealed block instances')
    return slots


def bind_slots(draft, planned):
    by_id = {slot['id']: slot for slot in planned}
    if 'blocks' in draft and 'slot_bindings' in draft:
        raise WorkspaceError('Provide a single source of target bindings for each planned instance')
    supplied = draft.get('slot_bindings', {})
    if 'blocks' in draft:
        rows = draft['blocks']
        if not isinstance(rows, list) or any(not isinstance(row, dict) or 'id' not in row for row in rows):
            raise WorkspaceError('Expected target bindings identified by planned instance ID')
        supplied = {row['id']: row for row in rows}
        if len(supplied) != len(rows):
            raise WorkspaceError('Duplicate model bindings for one planned slot')
    if not isinstance(supplied, dict) or supplied.keys() - by_id.keys():
        raise WorkspaceError('Return bindings only for the named planned instances')
    supplied = dict(supplied)
    proofs = draft.get('shared_conditions', {})
    if not isinstance(proofs, dict) or any(not isinstance(v, str) or not v.strip() for v in proofs.values()):
        raise WorkspaceError('Shared condition evidence must be explicit nonempty model text')
    found, result = set(), []
    inside = False
    for line in draft['asm'].splitlines(keepends=True):
        if re.match(r'^[ \t]*TEXT\s', line):
            inside = True
        if not re.match(r'^\s*//\s*BLOCK:', line):
            result.append(line)
            continue
        site = SITE.fullmatch(line)
        if not site or not inside:
            raise WorkspaceError('Place each planned // BLOCK: <id> at its actual execution site inside TEXT')
        indent, name, inline = site.groups()
        if name not in by_id or name in found:
            raise WorkspaceError(f'Unknown or repeated insertion site {name}; use the IDs from slot_contract')
        found.add(name)
        if inline:
            if name in supplied:
                raise WorkspaceError('Duplicate target bindings for '+name)
            supplied[name] = json.loads(inline)
        result.append(indent+'// BLOCK: '+name+'\n')
    if found != set(by_id) or supplied.keys() != by_id.keys():
        missing = sorted(by_id.keys() - (found & supplied.keys()))
        raise WorkspaceError('Missing actual insertion site or target bindings for '+', '.join(missing))
    instances = []
    for slot in planned:
        name = slot['id']
        binding = supplied[name]
        fixed = {k:slot[k] for k in ('id','template_id','source')}
        if not isinstance(binding, dict) or any(k in binding and binding[k] != value for k,value in fixed.items()):
            raise WorkspaceError('Model changed frozen identity or source lines for '+name)
        if set(binding) - fixed.keys() != UNKNOWN:
            raise WorkspaceError('Supply bindings, live_registers, live_flags and conditions_checked for '+name)
        checked = binding['conditions_checked']
        if not isinstance(checked, dict) or checked.keys() != slot['conditions'].keys():
            raise WorkspaceError('Supply the exact template condition keys for '+name)
        resolved = {}
        for key,value in checked.items():
            if isinstance(value,str) and value.startswith('@'):
                if value[1:] not in proofs:
                    raise WorkspaceError('Missing shared condition evidence for '+value)
                value = proofs[value[1:]]
            resolved[key] = value
        instance = {**binding, **fixed, 'conditions_checked':resolved}
        instances.append(instance)
    return ''.join(result), instances


def verify_sites(lines, slots):
    from plan9_resources import reachable_arm64_lines

    heads = [i for i,line in enumerate(lines) if re.match(r'^\s*TEXT\s', line)]
    if len(heads) != 1:
        raise WorkspaceError('Expected one TEXT containing the bound target slots')
    start, = heads
    body = [line.partition('//')[0].strip() for line in lines[start:]]
    reachable = reachable_arm64_lines(body)
    for slot in slots:
        span = slot['emitted']
        first = span['first_line'] - 1 - start
        end = span['last_line'] - start
        if first < 1 or end > len(body):
            raise WorkspaceError(f'Slot {slot["id"]} is outside its callable TEXT')
        opcode = next((i for i in range(first,end) if body[i] and not body[i].endswith(':') and not body[i].startswith('#')), None)
        if opcode is None or opcode not in reachable:
            raise WorkspaceError(f'Slot {slot["id"]} is unreachable from its callable TEXT')
