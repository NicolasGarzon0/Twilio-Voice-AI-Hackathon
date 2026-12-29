export const street = document.querySelector(".street");

/** Point every shop's eyes at a spot on the page. */
export function look(x, y) {
  for (const eye of document.querySelectorAll(".eye")) {
    const box = eye.getBoundingClientRect();
    const angle = Math.atan2(y - box.top - box.height / 2, x - box.left - box.width / 2);
    eye.querySelector(".pupil").style.transform =
      `translate(${Math.cos(angle) * 8}px, ${Math.sin(angle) * 8}px)`;
  }
}
