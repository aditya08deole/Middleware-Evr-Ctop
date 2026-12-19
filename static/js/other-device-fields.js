const otherDeviceFields = (() => {
    const editor = document.getElementById('other-device-fields');
    const rows = editor.querySelector('[data-mapping-rows]');
    const template = editor.querySelector('[data-mapping-template]');
    const typeName = editor.querySelector('#other-type-name');
    const method = editor.querySelector('#other-filter');
    const windowSize = editor.querySelector('#other-filter-window');
    const addButton = editor.querySelector('[data-add-mapping]');
    const initial = JSON.parse(editor.dataset.config || '{}');
    let active = false;

    function updateSource() {
        const isEmqx = document.getElementById('platform-emqx').checked;
        editor.querySelector('#other-source-hint').textContent = isEmqx
            ? 'Use the exact JSON key published by the device.'
            : 'Choose a ThingSpeak field. Use Number if CTOP expects a JSON number.';
        rows.querySelectorAll('[data-source-key]').forEach(input => {
            input.placeholder = isEmqx ? 'e.g. pressure' : 'field1–field8';
            if (isEmqx) {
                input.removeAttribute('list');
                input.removeAttribute('pattern');
            } else {
                input.setAttribute('list', 'field-options-list');
                input.setAttribute('pattern', 'field[1-8]');
            }
        });
    }

    function updateControls() {
        editor.querySelectorAll('input, select, button').forEach(input => {
            input.disabled = !active;
        });
        typeName.required = active;
        addButton.disabled = !active || rows.children.length >= 32;
        rows.querySelectorAll('[data-remove-mapping]').forEach(button => {
            button.disabled = !active || rows.children.length === 1;
        });
        const filterEnabled = active && method.value !== 'none';
        editor.querySelector('[data-other-window]').hidden = !filterEnabled;
        windowSize.disabled = !filterEnabled;
    }

    function clearTargetErrors() {
        rows.querySelectorAll('[data-target-key]').forEach(input => input.setCustomValidity(''));
    }

    function addRow(mapping = {}) {
        if (rows.children.length >= 32) return;
        const row = template.content.firstElementChild.cloneNode(true);
        row.querySelector('[data-source-key]').value = mapping.source || '';
        row.querySelector('[data-target-key]').value = mapping.target || '';
        row.querySelector('[data-value-type]').value = mapping.value_type || 'raw';
        row.querySelector('[data-remove-mapping]').addEventListener('click', () => {
            row.remove();
            clearTargetErrors();
            updateControls();
        });
        rows.appendChild(row);
        updateSource();
        updateControls();
    }

    function setActive(enabled) {
        active = enabled;
        editor.style.display = active ? 'block' : 'none';
        updateSource();
        updateControls();
    }

    function values() {
        const fields = Array.from(rows.children, row => ({
            source: row.querySelector('[data-source-key]').value.trim(),
            target: row.querySelector('[data-target-key]').value.trim(),
            value_type: row.querySelector('[data-value-type]').value
        }));
        return {
            other_config: {type_name: typeName.value.trim(), fields},
            filtering_method: method.value,
            filter_window: method.value === 'none' ? 5 : windowSize.valueAsNumber
        };
    }

    function validate() {
        clearTargetErrors();
        const keys = new Set();
        editor.querySelectorAll('input:not(:disabled)').forEach(input => {
            if (input.type === 'text') input.value = input.value.trim();
            if (input.hasAttribute('data-target-key')) {
                if (keys.has(input.value)) input.setCustomValidity('Use each CTOP key only once.');
                keys.add(input.value);
            }
        });
        return Array.from(editor.querySelectorAll('input:not(:disabled)')).every(input => input.reportValidity());
    }

    addButton.addEventListener('click', () => {
        addRow();
        rows.lastElementChild.querySelector('[data-source-key]').focus();
    });
    rows.addEventListener('input', clearTargetErrors);
    method.addEventListener('change', updateControls);
    document.querySelectorAll('input[name="data_source"]').forEach(input => input.addEventListener('change', updateSource));
    (initial.fields?.length ? initial.fields : [{}]).forEach(addRow);
    return {setActive, values, validate};
})();
