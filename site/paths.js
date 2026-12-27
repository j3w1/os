function draw() {
  const root = $('.relay,.pins', current);
  if (!root) return;
  const svg = $('.joins', root),
    parent = root.getBoundingClientRect();
  const box = (e) => {
    const b = e.getBoundingClientRect();
    return {
      left: b.left - parent.left,
      right: b.right - parent.left,
      top: b.top - parent.top,
      bottom: b.bottom - parent.top,
      x: b.left - parent.left + b.width / 2,
      y: b.top - parent.top + b.height / 2,
    };
  };
  const half = (x) => Math.round(x) + 0.5;
  let paths = '';
  const line = (d, c = '') => {
    paths += '<path class="' + c + '" d="' + d + '"/>';
  };
  const dot = (x, y) => line('M' + (x - 2.5) + ' ' + (y - 2.5) + 'h5v5h-5Z', 'point');
  if (root.matches('.relay')) {
    const mobile = getComputedStyle($('.hand', root)).display === 'block';
    const marks = all('.baton svg', root).map(box);
    marks.slice(1).forEach((b, i) => {
      const a = marks[i],
        c = i === 4 ? 'returned' : i === 5 ? 'passed' : '';
      const x = half(a.x),
        y = half(a.bottom + 4);
      const nextX = half(b.x),
        nextY = half(b.top - 5);
      if (mobile) {
        const mid = half(b.top - 18);
        const left = i === 4 ? 1.5 : 8.5;
        line(
          'M' + (a.left - 1) + ' ' + half(a.y) + 'H' + left + 'V' + mid + 'H' + nextX + 'V' + nextY,
          c,
        );
      } else if (i === 4) {
        const bend = half(b.left - 20);
        line('M' + x + ' ' + y + 'v14H' + bend + 'V' + half(b.y) + 'H' + (b.left - 4), c);
        line('M' + (b.left - 10) + ' ' + (half(b.y) - 5) + 'l6 5-6 5', c);
        return;
      } else {
        const mid = half((y + nextY) / 2);
        line('M' + x + ' ' + y + 'V' + mid + 'H' + nextX + 'V' + nextY, c);
      }
      line('M' + (nextX - 5) + ' ' + (nextY - 6) + 'l5 6 5-6', c);
    });
  } else {
    const board = box($('.board', root)),
      review = box($('.review', root));
    const next = box($('.decision', root)),
      who = box($('.board>span:nth-child(5)', root)),
      since = box($('.board>span:last-child', root));
    const mobile = who.top > review.bottom;
    all('.label', root).forEach((el, i) => {
      const label = box($('dt', el));
      const top = label.bottom < board.top;
      const fromX = half(label.x),
        fromY = half(top ? label.bottom + 1 : label.top - 1);
      const toY = half(top ? board.top : board.bottom - 1);
      const toX = half(
        mobile
          ? [who.left + 16, board.left + 24, since.right - 16, next.x][i]
          : [who.left + 28, review.left + 8, since.right - 18, next.x][i],
      );
      const mid = half(top ? toY - 15 : (fromY + toY) / 2);
      if (top) {
        const left = i === 1,
          x = half(left ? label.left - 3 : label.right + 3),
          side = half(left ? label.left - 12 : label.right + 12);
        line('M' + x + ' ' + half(label.y) + 'H' + side + 'V' + mid + 'H' + toX + 'V' + toY);
      } else line('M' + fromX + ' ' + fromY + 'V' + mid + 'H' + toX + 'V' + toY);
      dot(toX, toY);
    });
  }
  svg.innerHTML = paths;
}
