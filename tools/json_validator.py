"""GoldHEN and Toolbox JSON trainer validation (reader format v2)."""
import json
import re

JSON_READER_VERSION = 2
IMAGE_BASE = 0x400000
UINT32_MAX = 0xFFFFFFFF
INT32_MAX = 0x7FFFFFFF
UINT64_MAX = 0xFFFFFFFFFFFFFFFF

_HEX_DIGITS = re.compile(r'^[0-9a-fA-F]+$')
_DEC_DIGITS = re.compile(r'^[0-9]+$')


def _check_utf8_strings(value):
    if isinstance(value, str):
        value.encode('utf-8')
    elif isinstance(value, list):
        for item in value:
            _check_utf8_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode('utf-8')
            _check_utf8_strings(item)


def json_fields(pairs):
    fields = {}
    for name, value in pairs:
        key = name.lower()
        if key in fields:
            raise ValueError('Duplicate trainer JSON property: ' + name)
        fields[key] = value
    return fields


def invalid_number(token):
    raise ValueError('Invalid JSON number: ' + token)


def parse_standard_json(data):
    """Parse strict UTF-8 standard JSON with unique case-insensitive keys."""
    raw = data[3:] if data.startswith(b'\xef\xbb\xbf') else data
    text = raw.decode('utf-8')
    value = json.loads(text, object_pairs_hook=json_fields, parse_constant=invalid_number)
    _check_utf8_strings(value)
    return value


def _scalar_value(obj, name):
    if name not in obj:
        return None
    val = obj[name]
    if val is None or isinstance(val, (dict, list)):
        return None
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, bool):
        return 'true' if val else 'false'
    if isinstance(val, int):
        return str(val)
    return json.dumps(val, separators=(',', ':'))


def _parse_hex_u64(text):
    if text is None:
        return None
    digits = text[2:] if text[:2].lower() == '0x' else text
    digits = digits.strip()
    if not _HEX_DIGITS.fullmatch(digits):
        return None
    value = int(digits, 16)
    return value if value <= UINT64_MAX else None


def _parse_dec_int(text, maximum):
    if text is None or not _DEC_DIGITS.fullmatch(text):
        return None
    value = int(text)
    return value if value <= maximum else None


def _parse_hex_bytes(text):
    if text is None:
        return None
    digits = ''.join(ch for ch in text if ch not in ('-', ',') and not ch.isspace())
    if not digits or (len(digits) & 1) != 0 or not _HEX_DIGITS.fullmatch(digits):
        return None
    return len(digits) // 2


def _toolbox_minimum(mods):
    if not isinstance(mods, list) or not mods:
        return None
    lowest = None
    for mod in mods:
        if not isinstance(mod, dict):
            continue
        memory = mod.get('memory')
        if not isinstance(memory, list):
            continue
        for cell in memory:
            if not isinstance(cell, dict) or 'section' in cell or 'absolute' in cell:
                continue
            offset = _parse_hex_u64(_scalar_value(cell, 'offset'))
            if offset is None:
                continue
            if 'hint' not in mod or mod['hint'] is not None:
                return None
            lowest = offset if lowest is None else min(lowest, offset)
    return lowest


def _read_cell(cell, master, toolbox):
    has_section = 'section' in cell
    extended = 'sectionoffset' in cell
    logical = any(key in cell for key in ('sectionname', 'sectionprotection', 'logicaloffset'))
    explicit_absolute = 'absolute' in cell

    offset = _parse_hex_u64(_scalar_value(cell, 'offset'))
    if offset is None:
        return None, 'Invalid hexadecimal offset.'

    section = 0
    if has_section:
        section = _parse_dec_int(_scalar_value(cell, 'section'), INT32_MAX)
        if section is None:
            return None, 'Invalid section number.'

    absolute = toolbox and not has_section
    if explicit_absolute:
        flag = cell['absolute']
        if not isinstance(flag, bool):
            return None, 'Invalid absolute flag.'
        absolute = flag
        if absolute and has_section:
            return None, 'Conflicting address formats.'

    if extended:
        if not has_section:
            return None, 'Invalid section fallback.'
        offset = _parse_hex_u64(_scalar_value(cell, 'sectionoffset'))
        if offset is None:
            return None, 'Invalid section fallback.'

    if absolute:
        if offset < IMAGE_BASE:
            return None, 'Absolute address is below the image base.'
        offset -= IMAGE_BASE

    logical_offset = None
    if logical:
        section_name = cell.get('sectionname')
        prot = _parse_dec_int(_scalar_value(cell, 'sectionprotection'), UINT32_MAX)
        rel = _parse_hex_u64(_scalar_value(cell, 'logicaloffset'))
        if (not extended or section <= 0 or not isinstance(section_name, str)
                or not section_name.strip() or prot is None or rel is None):
            return None, 'Incomplete or invalid logical section metadata.'
        logical_offset = rel

    on_len = _parse_hex_bytes(_scalar_value(cell, 'on'))
    if on_len is None:
        return None, 'Invalid or empty on value.'

    limit = UINT64_MAX - on_len
    offline_base = IMAGE_BASE + (section << 32)
    if offset > limit - offline_base or (logical_offset is not None and logical_offset > limit):
        return None, 'The memory range overflows the address space.'

    off_len = _parse_hex_bytes(_scalar_value(cell, 'off'))
    if off_len != on_len:
        if master and 'off' in cell:
            return None, 'Invalid master restore value.'
        off_len = None

    return off_len is not None, None


def _read_mod(mod, master, toolbox):
    if not isinstance(mod, dict):
        return False, False, 'The mod has no memory entries.'
    memory = mod.get('memory')
    if not isinstance(memory, list) or not memory:
        return False, False, 'The mod has no memory entries.'

    has_missing_off = False
    for cell in memory:
        if not isinstance(cell, dict):
            return False, False, 'The memory entry is not an object.'
        has_off, error = _read_cell(cell, master, toolbox)
        if error is not None:
            return False, False, error
        if not has_off:
            has_missing_off = True

    if not master and has_missing_off:
        return False, True, 'Missing, malformed or mismatched restore value.'
    return True, True, None


def validate_json_trainer(data):
    """Validate raw JSON trainer bytes against v2 reader rules.

    Returns (parsed_root_or_None, result_dict).
    """
    try:
        raw = data[3:] if data.startswith(b'\xef\xbb\xbf') else data
        raw.decode('utf-8')
    except UnicodeDecodeError:
        return None, {
            'supported': False,
            'jsonReaderVersion': JSON_READER_VERSION,
            'reason': 'Bundle trainers require standard UTF-8 JSON with unique field names.',
        }

    try:
        root = parse_standard_json(data)
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError, json.JSONDecodeError):
        return None, {
            'supported': False,
            'jsonReaderVersion': JSON_READER_VERSION,
            'reason': 'Bundle trainers require standard UTF-8 JSON with unique field names.',
        }

    if not isinstance(root, dict):
        return None, {
            'supported': False,
            'jsonReaderVersion': JSON_READER_VERSION,
            'reason': 'The JSON trainer is malformed.',
        }

    mods = root.get('mods') if isinstance(root.get('mods'), list) else []
    minimum = _toolbox_minimum(mods)
    toolbox = minimum is not None and minimum >= IMAGE_BASE

    has_master = 'master' in root
    if has_master:
        ok, _, reason = _read_mod(root['master'], True, toolbox)
        if not ok:
            return None, {
                'supported': False,
                'jsonReaderVersion': JSON_READER_VERSION,
                'reason': 'Invalid master code. ' + reason,
            }

    unavailable = []
    has_readonly_mod = False
    first_error = None
    for index, mod in enumerate(mods):
        ok, parsed_cells, reason = _read_mod(mod, False, toolbox)
        if not ok:
            unavailable.append(index)
            if first_error is None:
                first_error = reason
            if parsed_cells:
                has_readonly_mod = True

    if len(unavailable) == len(mods):
        if has_readonly_mod:
            reason = 'No mod has complete restore data.'
        else:
            reason = 'The JSON trainer has no usable mods.'
            if first_error:
                reason += ' ' + first_error
        return None, {
            'supported': False,
            'jsonReaderVersion': JSON_READER_VERSION,
            'reason': reason,
        }

    entries = 0
    for mod in mods + ([root['master']] if has_master else []):
        memory = mod.get('memory') if isinstance(mod, dict) else None
        if isinstance(memory, list):
            entries += len(memory)

    result = {
        'supported': True,
        'jsonReaderVersion': JSON_READER_VERSION,
        'modCount': len(mods) + (1 if has_master else 0),
        'entryCount': entries,
    }
    if unavailable:
        result['unavailableMods'] = unavailable
    return root, result
