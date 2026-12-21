// Group the current digits again after each keystroke, including mid-string edits.
function formatAmountValue(value) {
    const raw = String(value ?? '').replaceAll(',', '');
    if (!raw || raw === '-' || !/^-?\d{0,12}(?:\.\d{0,2})?$/.test(raw)) return raw;
    const [digits, cents] = raw.replace('-', '').split('.');
    const whole = Number(digits).toLocaleString('en-US');
    return (raw.startsWith('-') ? '-' : '') + whole + (cents === undefined ? '' : '.' + cents);
}
function cleanAmountValue(value) {
    const s = String(value || '0').trim() || '0';
    return /^-?\d{1,3}(,\d{3})*(\.\d{1,2})?$/.test(s) ? s.replaceAll(',', '') : s;
}
function formatPaymentInput(input, event) {
    const value = input.value;
    if (event.inputType === 'insertFromPaste' && value.includes(',') && cleanAmountValue(value) === value) return;
    const remaining = value.slice(input.selectionStart).replaceAll(',', '').length;
    input.value = formatAmountValue(value);
    let pos = input.value.length;
    for (let left = remaining; left && pos; ) if (input.value[--pos] !== ',') left--;
    input.setSelectionRange(pos, pos);
}
