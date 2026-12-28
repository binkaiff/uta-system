let editingInvoiceId = null;

function showInvoiceToast(message, type = 'success') {
    const toast = document.getElementById('invoiceToast');
    if (!toast) return;

    toast.innerHTML = `<i class="fas ${type === 'success' ? 'fa-circle-check' : 'fa-circle-exclamation'}"></i><span>${escapeHtml(message)}</span>`;
    toast.className = `invoice-toast show ${type}`;
    clearTimeout(window.invoiceToastTimer);
    window.invoiceToastTimer = setTimeout(() => {
        toast.className = 'invoice-toast';
    }, 2400);
}

async function initializeInvoicePage() {
    const dateField = document.getElementById('invDate');
    if (dateField) dateField.value = new Date(Date.now()-new Date().getTimezoneOffset()*60000).toISOString().slice(0,10);

    const editId = Number(new URLSearchParams(window.location.search).get('edit') || 0);
    if (editId) {
        await loadInvoiceForEdit(editId);
    } else {
        document.getElementById('invNumber').value='';
    document.getElementById('invoiceNote').value='';
        addItem('', 1, 0);
        previewInvoice();
        window.UTA_CANDIDATE_TAB_DRAFT?.restore(); // UTA_CANDIDATE_TAB_DRAFT_V1
    }
}

async function loadInvoiceForEdit(invoiceId) {
    try {
        const response = await fetch(`/api/candidate/invoices/${invoiceId}`);
        const data = await response.json();
        if (!response.ok || !data.success) {
            showInvoiceToast(data.message || 'Unable to load invoice.', 'error');
            await resetForm();
            return;
        }

        const invoice = data.invoice;
        document.getElementById('invoiceNote').value=invoice.note||'';
        signing.load(invoice);
        editingInvoiceId = Number(invoice.id);
        document.getElementById('invNumber').value = invoice.invoiceNo || '';
        document.getElementById('invDate').value = invoice.date || '';
        document.getElementById('clientName').value = invoice.clientName || '';
        document.getElementById('passportNo').value = invoice.passportNo || '';
        document.getElementById('destination').value = invoice.destination || '';

        const tbody = document.getElementById('itemsBody');
        tbody.innerHTML = '';
        const items = Array.isArray(invoice.items) && invoice.items.length ? invoice.items : [{ description: '', quantity: 1, price: 0 }];
        items.forEach(item => addItem(item.description || '', Number(item.quantity || 1), Number(item.price || 0)));

        setEditMode(true);
        calculateTotals();
        previewInvoice();
        window.UTA_CANDIDATE_TAB_DRAFT?.restore();
    } catch (error) {
        console.error(error);
        showInvoiceToast('Unable to load invoice.', 'error');
    }
}

function setEditMode(enabled) {
    const title = document.getElementById('invoiceFormTitle');
    const text = document.getElementById('saveInvoiceText');
    if (title) title.textContent = enabled ? 'Edit Invoice' : 'Create New Invoice';
    if (text) text.textContent = enabled ? 'Update Invoice' : 'Save Invoice';
}

function formatNumber(value) {
    return Number(value || 0).toLocaleString('en-LK', { maximumFractionDigits: 2 });
}

function escapeHtml(value) {
    return String(value ?? '')
        .replaceAll('&', '&amp;')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;')
        .replaceAll('"', '&quot;')
        .replaceAll("'", '&#039;');
}

function addItem(description = '', quantity = 1, price = 0) {
    const tbody = document.getElementById('itemsBody');
    if(tbody.rows.length>=4 && !description)return showInvoiceToast('Maximum four entries per invoice.','error');
    const row = tbody.insertRow();
    row.innerHTML = `
        <td><input type="text" class="item-desc" placeholder="Enter description" value="${escapeHtml(description)}"></td>
        <td><input type="number" class="item-qty" value="${quantity}" min="1" step="1" required></td>
        <td><input type="number" class="item-price" value="${price}" min="0" step="0.01" required></td>
        <td><input type="text" class="item-total" readonly></td>
        <td><button type="button" class="remove-btn" onclick="removeItem(this)" title="Remove item"><i class="fas fa-trash"></i></button></td>
    `;

    row.querySelector('.item-qty').addEventListener('input', () => updateItemTotal(row));
    row.querySelector('.item-price').addEventListener('input', () => updateItemTotal(row));
    row.querySelector('.item-desc').addEventListener('input', previewInvoice);
    updateItemTotal(row);
}

function removeItem(button) {
    if (document.querySelectorAll('#itemsBody tr').length <= 1) {
        showInvoiceToast('Keep at least one payment item. Edit this row or add another first.', 'error');
        return;
    }
    const row = button.closest('tr');
    if (row) row.remove();
    calculateTotals();
    previewInvoice();
}

function updateItemTotal(row) {
    const quantity = parseFloat(row.querySelector('.item-qty').value) || 0;
    const price = parseFloat(row.querySelector('.item-price').value) || 0;
    row.querySelector('.item-total').value = formatNumber(quantity * price);
    calculateTotals();
    previewInvoice();
}

function calculateTotals() {
    let subtotal = 0;
    document.querySelectorAll('#itemsBody tr').forEach(row => {
        subtotal += parseFloat(String(row.querySelector('.item-total').value).replace(/,/g, '')) || 0;
    });
    document.getElementById('subtotal').textContent = `LKR ${formatNumber(subtotal)}`;
    document.getElementById('vat').textContent = 'LKR 0';
    document.getElementById('grandTotal').textContent = `LKR ${formatNumber(subtotal)}`;
}

function getInvoiceData() {
    const items = [];
    document.querySelectorAll('#itemsBody tr').forEach(row => {
        const description = row.querySelector('.item-desc').value.trim();
        const quantity = parseFloat(row.querySelector('.item-qty').value) || 0;
        const price = parseFloat(row.querySelector('.item-price').value) || 0;
        items.push({ description, quantity, price, total: quantity * price });
    });

    const subtotal = items.reduce((sum, item) => sum + item.total, 0);
    return {
        ...signing.data(), id:editingInvoiceId, note:document.getElementById('invoiceNote').value.trim(),
        invoiceNo: document.getElementById('invNumber').value.trim(),
        date: document.getElementById('invDate').value,
        clientName: document.getElementById('clientName').value.trim(),
        passportNo: document.getElementById('passportNo').value.trim(),
        destination: document.getElementById('destination').value.trim(),
        items,
        subtotal,
        vat: 0,
        grandTotal: subtotal
    };
}

function previewInvoice(){drawProof('invoice',getInvoiceData());}

async function saveInvoice() {
    const data = getInvoiceData();
    if(!data.invoiceNo)return showInvoiceToast('Enter the invoice number.','error');
    if(![...document.querySelectorAll('input[type=number]')].every(x=>x.reportValidity()))return;
    if (!data.clientName) { showInvoiceToast('Please enter the client name.', 'error'); return; }
    if (!data.date) { showInvoiceToast('Please select the invoice date.', 'error'); return; }
    if (data.items.length === 0) { showInvoiceToast('Please add at least one payment item.', 'error'); return; }
    if (data.items.length > 4) { showInvoiceToast('Maximum 4 payment items for this receipt size.', 'error'); return; }

    const button = document.getElementById('saveInvoiceBtn');
    if (button) button.disabled = true;

    try {
        const isEditing = Boolean(editingInvoiceId);
        const response = await fetch(isEditing ? `/api/candidate/invoices/${editingInvoiceId}` : '/api/candidate/invoices', {
            method: isEditing ? 'PUT' : 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        const result = await response.json();
        if (!response.ok || !result.success) {
            showInvoiceToast(result.message || 'Unable to save invoice.', 'error');
            return;
        }

        window.UTA_CANDIDATE_TAB_DRAFT?.clear();
        editingInvoiceId = Number(result.invoice.id);
        document.getElementById('invNumber').value = result.invoice.invoiceNo;
        previewInvoice();
        setEditMode(true);
        showInvoiceToast(isEditing ? 'Invoice updated' : 'Invoice saved', 'success');
        window.history.replaceState({}, '', `${window.location.pathname}?edit=${editingInvoiceId}`);
    } catch (error) {
        console.error(error);
        showInvoiceToast('Unable to save invoice. Please try again.', 'error');
    } finally {
        if (button) button.disabled = false;
    }
}

async function resetForm() {
    window.UTA_CANDIDATE_TAB_DRAFT?.clear();
    signing.load();
    editingInvoiceId = null;
    window.history.replaceState({}, '', window.location.pathname);
    document.getElementById('clientName').value = '';
    document.getElementById('passportNo').value = '';
    document.getElementById('destination').value = '';
    document.getElementById('invDate').value = new Date(Date.now()-new Date().getTimezoneOffset()*60000).toISOString().slice(0,10);
    document.getElementById('itemsBody').innerHTML = '';
    addItem('', 1, 0);
    setEditMode(false);
    document.getElementById('invNumber').value='';
    document.getElementById('invoiceNote').value='';
    calculateTotals();
    previewInvoice();
}

function printInvoice(){drawProof('invoice',getInvoiceData(),true)}
document.querySelector('.invoice-form-card').addEventListener('input',previewInvoice);
initializeInvoicePage();
