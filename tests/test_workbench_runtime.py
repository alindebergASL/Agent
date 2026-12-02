import importlib.util
import os
import unittest
from io import BytesIO
from unittest.mock import patch

from openpyxl import load_workbook

from work_agent.workbench import MAX_LOG_BYTES, execute


@unittest.skipUnless(
    os.environ.get("WORK_AGENT_WORKBENCH") == "1" or importlib.util.find_spec("wasi_python"),
    "requires the optional Python workbench runtime",
)
class WorkbenchRuntimeTests(unittest.TestCase):
    def test_guest_sees_only_selected_inputs_and_preserves_host_state(self):
        code = """
import os, socket, subprocess, sys
from pathlib import Path
assert sys.platform == 'wasi'
assert 'WORKBENCH_TEST_HOST_VALUE' not in os.environ
assert os.listdir('/inputs') == ['selected file.csv']
assert not Path('/inputs/unselected.csv').exists()
for operation in (socket.socket, lambda: subprocess.run(['/bin/sh'])):
    try:
        operation()
    except (OSError, NotImplementedError):
        pass
    else:
        raise AssertionError('guest opened a socket or started a shell')
f = Path('/inputs/selected file.csv')
try:
    f.write_text('changed')
except OSError:
    pass
else:
    raise AssertionError('input was writable')
print(f.read_text().strip())
print('diagnostic', file=sys.stderr)
"""
        inputs = {'selected file.csv': b'0007\n'}
        with patch.dict(os.environ, {'WORKBENCH_TEST_HOST_VALUE': 'private'}):
            result = execute(code, inputs)
        self.assertEqual((result.stdout, result.stderr, result.output), ('0007\n', 'diagnostic\n', None))
        self.assertEqual(inputs['selected file.csv'], b'0007\n')

    def test_xlsx_output_reopens_independently(self):
        code = """
import csv, xlsxwriter
with open('/inputs/store.csv') as f:
    row = next(csv.DictReader(f))
with xlsxwriter.Workbook('/outputs/report.xlsx', {'in_memory': True}) as book:
    sheet = book.add_worksheet('Inventory')
    sheet.write_string('A1', row['id'])
    sheet.write_number('B1', int(row['on_hand']))
"""
        result = execute(code, {'store.csv': b'id,on_hand\n0007,15\n'}, 'report.xlsx')
        book = load_workbook(BytesIO(result.output), read_only=True, data_only=True)
        try:
            self.assertEqual(list(book['Inventory'].values), [('0007', 15)])
        finally:
            book.close()

    def test_rejects_failure_after_write_and_missing_output(self):
        with self.assertRaisesRegex(ValueError, 'calculation failed'):
            execute("open('/outputs/a.csv', 'w').write('partial'); raise ValueError('calculation failed')", {}, 'a.csv')
        with self.assertRaisesRegex(ValueError, 'did not create'):
            execute("print('finished')", {}, 'a.csv')
        self.assertEqual(execute("open('/outputs/a.md', 'w').write('saved')", {}, 'a.md').output, b'saved')

    def test_disallows_extra_files_even_when_guest_catches_refusal(self):
        code = """
try:
    open('/outputs/extra.csv', 'w').close()
except OSError:
    pass
"""
        for output in (None, 'expected.csv'):
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, 'declared output'):
                execute(code, {}, output)

    def test_output_and_log_byte_limits(self):
        writer = "with open('/outputs/a.csv', 'wb') as f: f.write(b'x' * {})"
        self.assertEqual(len(execute(writer.format(1 << 20), {}, 'a.csv').output), 1 << 20)
        with self.assertRaisesRegex(ValueError, '1 MiB'):
            execute(writer.format((1 << 20) + 1), {}, 'a.csv')
        with self.assertRaisesRegex(ValueError, 'log limit'):
            execute(f"print('x' * {MAX_LOG_BYTES})", {})

    def test_run_is_bounded_by_deadline_or_fuel(self):
        with patch('work_agent.workbench._GUEST_DEADLINE', 0.25):
            with self.assertRaisesRegex(ValueError, 'deadline|fuel'):
                execute('while True: pass', {})

    def test_pandas_import_and_calculation_fit_the_fuel_budget(self):
        result = execute("import pandas as pd; print(pd.Series([2, 3]).sum())", {})
        self.assertEqual(result.stdout.strip(), "5")


class WorkbenchArgumentTests(unittest.TestCase):
    def test_rejects_invalid_names_before_starting_guest(self):
        for output in ('../report.csv', 'doc/report.csv', 'report.exe'):
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, 'filename'):
                execute('pass', {}, output)
        with self.assertRaisesRegex(ValueError, 'flat filename'):
            execute('pass', {'../source.csv': b'1'})
