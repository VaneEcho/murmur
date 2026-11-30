(() => {
  function monthDate(month, offset = 0) {
    const [year, number] = month.split('-').map(Number);
    const day = new Date(0);
    day.setUTCFullYear(year, number - 1, 1 + offset);
    return day;
  }

  const iso = date => date.toISOString().slice(0, 10);
  const fieldLabel = value => value ? `${Number(value.slice(0, 4))}年${Number(value.slice(5, 7))}月${Number(value.slice(8))}日` : '选择日期';

  class MurmurDate extends HTMLElement {
    connectedCallback() {
      if (this.trigger) return;
      this.innerHTML = `<button type="button" class="date-trigger" aria-expanded="false">
        <span class="date-icon" aria-hidden="true"></span><span class="date-value"></span><span class="date-chevron" aria-hidden="true"></span>
      </button><div class="date-panel" hidden></div>`;
      this.trigger = this.firstElementChild;
      this.panel = this.lastElementChild;
      this.trigger.addEventListener('click', () => this.panel.hidden ? this.open() : this.close());
      this.addEventListener('keydown', event => this.onKey(event));
      this.updateLabel();
    }

    get value() { return this.getAttribute('value') || ''; }
    set value(value) {
      this.setAttribute('value', value || '');
      this.updateLabel();
    }

    get today() { return document.documentElement.dataset.today; }

    updateLabel() {
      if (!this.trigger) return;
      this.trigger.querySelector('.date-value').textContent = fieldLabel(this.value);
      this.trigger.setAttribute('aria-label', `${this.getAttribute('label')}：${fieldLabel(this.value)}`);
      this.trigger.classList.toggle('empty', !this.value);
    }

    open() {
      document.querySelectorAll('murmur-date').forEach(picker => { if (picker !== this) picker.close(); });
      this.panel.hidden = false;
      this.trigger.setAttribute('aria-expanded', 'true');
      this.render((this.value || this.today).slice(0, 7));
      (this.panel.querySelector('.selected') || this.panel.querySelector('.today') || this.panel.querySelector('.date-day')).focus();
    }

    close(returnFocus = false) {
      if (!this.panel || this.panel.hidden) return;
      this.panel.hidden = true;
      this.trigger.setAttribute('aria-expanded', 'false');
      if (returnFocus) this.trigger.focus();
    }

    select(value) {
      this.value = value;
      this.close(true);
      this.dispatchEvent(new Event('change', { bubbles: true }));
    }

    render(month) {
      this.month = month;
      const first = monthDate(month);
      const year = first.getUTCFullYear();
      const number = first.getUTCMonth();
      const end = monthDate(month, 32);
      end.setUTCDate(0);
      const offset = (first.getUTCDay() + 6) % 7;
      const weekdays = Array.from('一二三四五六日', day => `<span>${day}</span>`).join('');
      const dates = Array.from({length: end.getUTCDate()}, (_, index) => {
        const value = iso(monthDate(month, index));
        const selected = value === this.value;
        const today = value === this.today;
        return `<button type="button" class="date-day${selected ? ' selected' : ''}${today ? ' today' : ''}"
          data-date="${value}" aria-label="${fieldLabel(value)}" aria-pressed="${selected}" ${today ? 'aria-current="date"' : ''}>${index + 1}</button>`;
      }).join('');
      this.panel.innerHTML = `<div class="date-month">
        <button type="button" data-step="-1" aria-label="上个月" ${month === '0001-01' ? 'disabled' : ''}>‹</button>
        <strong aria-live="polite">${year} 年 ${number + 1} 月</strong>
        <button type="button" data-step="1" aria-label="下个月" ${month === '9999-12' ? 'disabled' : ''}>›</button>
      </div><div class="date-grid">${weekdays}${'<span></span>'.repeat(offset)}${dates}</div>
      <div class="date-footer"><button type="button" data-today>今天</button></div>`;
      this.panel.querySelectorAll('[data-step]').forEach(button => {
        button.onclick = () => {
          const next = monthDate(this.month);
          next.setUTCMonth(next.getUTCMonth() + Number(button.dataset.step));
          this.render(iso(next).slice(0, 7));
          this.panel.querySelector(`[data-step="${button.dataset.step}"]`).focus();
        };
      });
      this.panel.querySelectorAll('[data-date]').forEach(button => {
        button.onclick = () => this.select(button.dataset.date);
      });
      this.panel.querySelector('[data-today]').onclick = () => this.select(this.today);
    }

    onKey(event) {
      if (this.panel.hidden) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        this.close(true);
        return;
      }
      const offset = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7}[event.key];
      if (!offset || !event.target.matches('.date-day')) return;
      event.preventDefault();
      const start = new Date(`${event.target.dataset.date}T00:00:00Z`);
      start.setUTCDate(start.getUTCDate() + offset);
      if (start.getUTCFullYear() < 1 || start.getUTCFullYear() > 9999) return;
      const day = iso(start);
      if (day.slice(0, 7) !== this.month) this.render(day.slice(0, 7));
      this.panel.querySelector(`[data-date="${day}"]`).focus();
    }
  }

  customElements.define('murmur-date', MurmurDate);
  document.addEventListener('click', event => {
    document.querySelectorAll('murmur-date').forEach(picker => { if (!picker.contains(event.target)) picker.close(); });
  });
})();
