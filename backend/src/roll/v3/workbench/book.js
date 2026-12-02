export function bookLabel({ book_id, simulated }) {
  if (book_id === "real" && !simulated) return "实盘账本";
  if (book_id === "m0a-example" && simulated) return "演练账本";
  return book_id + (simulated ? "（模拟）" : "（实盘）");
}

export function planRequest(book, simulated, symbols) {
  return { book_id: book, simulated: Boolean(simulated), symbols };
}
