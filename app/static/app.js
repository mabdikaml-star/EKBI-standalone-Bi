(() => {
  'use strict';

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  const parseData = (value, fallback) => {
    try { return JSON.parse(value); } catch (_error) { return fallback; }
  };

  const mappingForm = document.getElementById('mapping-form');
  if (mappingForm) {
    const roles = parseData(mappingForm.dataset.roles, {});
    const grains = parseData(mappingForm.dataset.grains, {});
    const statusFields = parseData(mappingForm.dataset.statusFields, {});
    const labels = parseData(mappingForm.dataset.roleLabels, {});
    const tables = parseData(mappingForm.dataset.tables, []);
    const root = document.getElementById('mapping-cards');
    const controls = new Map();

    function option(select, value, text) {
      const item = document.createElement('option');
      item.value = value;
      item.textContent = text;
      select.appendChild(item);
    }

    function addMappingField(parent, field, columns, initial) {
      const label = el('label', 'mapping-field');
      label.appendChild(el('span', '', field.replaceAll('_', ' ')));
      const select = el('select', 'mapping-select');
      select.dataset.canonicalField = field;
      option(select, '', 'Not mapped');
      columns.forEach((column) => option(select, column, column));
      if (initial && columns.includes(initial)) select.value = initial;
      else if (columns.includes(field)) select.value = field;
      label.appendChild(select);
      parent.appendChild(label);
      return select;
    }

    function renderTable(container, table, config, role) {
      container.replaceChildren();
      if (role === 'unassigned') return;
      const columns = table.columns || [];
      const mapping = config.mapping || {};
      const fieldSet = roles[role] || [];
      const grid = el('div', 'mapping-field-grid');
      const selectors = {};
      fieldSet.forEach((field) => {
        selectors[field] = addMappingField(grid, field, columns, mapping[field]);
      });
      container.appendChild(grid);

      const statusField = statusFields[role];
      const inclusion = el('div', 'status-control');
      if (statusField) {
        const statusSelect = selectors[statusField];
        const box = el('label', 'mapping-wide-field');
        box.appendChild(el('span', '', 'Exact eligible status values (one per line; blank and unselected rows are excluded)'));
        const textarea = el('textarea', 'status-values');
        textarea.rows = 3;
        textarea.placeholder = 'posted\napproved';
        textarea.value = (config.included_statuses || []).join('\n');
        textarea.dataset.statusInput = 'true';
        box.appendChild(textarea);
        inclusion.appendChild(box);
        const statusHelp = el('small', 'mapping-help', `The status field is ${statusField}. Map it above, then enter exact source values; the application does not infer their meaning.`);
        inclusion.appendChild(statusHelp);
      } else {
        inclusion.appendChild(el('small', 'mapping-help', 'This role has no status field contract. Confirm all rows only if they are eligible.'));
      }
      const allRowsLabel = el('label', 'check-row mapping-all-rows');
      const allRows = el('input');
      allRows.type = 'checkbox';
      allRows.checked = config.all_rows_eligible_confirmed === true;
      allRows.dataset.allRows = 'true';
      allRowsLabel.appendChild(allRows);
      allRowsLabel.appendChild(document.createTextNode(' Confirm all rows are eligible when no status field is mapped'));
      inclusion.appendChild(allRowsLabel);
      container.appendChild(inclusion);

      const grainSelect = el('select', 'grain-select');
      grainSelect.dataset.grain = 'true';
      option(grainSelect, '', 'Confirm row grain');
      (grains[role] || []).forEach((grain) => option(grainSelect, grain, grain.replaceAll('_', ' ')));
      if (config.grain_confirmed) grainSelect.value = config.grain_confirmed;
      const grainLabel = el('label', 'mapping-grain');
      grainLabel.appendChild(el('span', '', 'Confirmed row grain'));
      grainLabel.appendChild(grainSelect);
      container.appendChild(grainLabel);

      controls.set(table.table_key, { table, selectors, statusInput: inclusion.querySelector('[data-status-input="true"]'), allRows, grainSelect, role });
      if (statusField && selectors[statusField]) {
        const updateStatusRequirement = () => {
          const hasMappedStatus = Boolean(selectors[statusField].value);
          const textArea = inclusion.querySelector('.status-values');
          if (textArea) textArea.disabled = !hasMappedStatus;
          allRows.disabled = hasMappedStatus;
          if (hasMappedStatus) allRows.checked = false;
        };
        selectors[statusField].addEventListener('change', updateStatusRequirement);
        updateStatusRequirement();
      }
    }

    tables.forEach((table) => {
      const config = { ...table };
      const card = el('article', 'mapping-card');
      card.dataset.tableKey = table.table_key;
      const head = el('div', 'mapping-card-head');
      const identity = el('div');
      identity.appendChild(el('h3', '', table.label || 'Uploaded table'));
      identity.appendChild(el('p', 'muted', `${table.row_count} non-empty rows · ${table.columns.length} columns`));
      head.appendChild(identity);
      const roleLabel = el('label', 'role-select-label');
      roleLabel.appendChild(el('span', '', 'Assign table role'));
      const roleSelect = el('select', 'role-select');
      roleSelect.dataset.role = 'true';
      option(roleSelect, 'unassigned', labels.unassigned || 'Not assigned');
      Object.keys(roles).forEach((role) => option(roleSelect, role, labels[role] || role));
      roleSelect.value = table.role || 'unassigned';
      roleLabel.appendChild(roleSelect);
      head.appendChild(roleLabel);
      card.appendChild(head);
      const body = el('div', 'mapping-card-body');
      card.appendChild(body);
      root.appendChild(card);
      const rerender = () => {
        config.role = roleSelect.value;
        if (config.role === 'unassigned') config.mapping = {};
        renderTable(body, table, config, roleSelect.value);
      };
      roleSelect.addEventListener('change', rerender);
      rerender();
    });

    mappingForm.addEventListener('submit', (event) => {
      const configs = [];
      for (const table of tables) {
        const card = root.querySelector(`[data-table-key="${CSS.escape(table.table_key)}"]`);
        const role = card.querySelector('[data-role="true"]').value;
        const controlsForTable = controls.get(table.table_key);
        if (role === 'unassigned' || !controlsForTable) {
          configs.push({ table_key: table.table_key, role, mapping: {}, grain_confirmed: null, included_statuses: [], all_rows_eligible_confirmed: false });
          continue;
        }
        const mapping = {};
        Object.entries(controlsForTable.selectors).forEach(([field, select]) => {
          if (select.value) mapping[field] = select.value;
        });
        const statusField = statusFields[role];
        const mappedStatus = statusField && mapping[statusField];
        const statusArea = card.querySelector('.status-values');
        const statuses = mappedStatus && statusArea ? statusArea.value.replaceAll('\r', '').split('\n').filter((line) => line !== '') : [];
        configs.push({
          table_key: table.table_key,
          role,
          mapping,
          grain_confirmed: controlsForTable.grainSelect.value || null,
          included_statuses: statuses,
          all_rows_eligible_confirmed: !mappedStatus && controlsForTable.allRows.checked,
        });
      }
      document.getElementById('table-config-json').value = JSON.stringify(configs);
      if (!document.getElementById('table-config-json').value) event.preventDefault();
    });
  }

  document.querySelectorAll('form[data-confirm]').forEach((form) => {
    form.addEventListener('submit', (event) => {
      if (!window.confirm(form.dataset.confirm)) event.preventDefault();
    });
  });

  document.querySelectorAll('[data-demo-default]').forEach((field) => {
    if (!field.value) field.value = field.dataset.demoDefault;
  });

  const search = document.getElementById('metric-search');
  const statusFilter = document.getElementById('metric-status-filter');
  const visibleCount = document.getElementById('metric-visible-count');
  if (search && statusFilter) {
    const cards = Array.from(document.querySelectorAll('.metric-card'));
    const apply = () => {
      const query = search.value.toLowerCase().trim();
      const status = statusFilter.value;
      let visible = 0;
      cards.forEach((card) => {
        const matchesText = !query || card.dataset.metric.toLowerCase().includes(query) || card.textContent.toLowerCase().includes(query);
        const matchesStatus = status === 'all' || card.dataset.status === status;
        const show = matchesText && matchesStatus;
        card.hidden = !show;
        if (show) visible += 1;
      });
      if (visibleCount) visibleCount.textContent = `${visible} of ${cards.length} metrics`;
    };
    search.addEventListener('input', apply);
    statusFilter.addEventListener('change', apply);
    apply();
  }
})();
