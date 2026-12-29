import { look } from "./street.js";

const play = document.getElementById("play");
const lines = [...document.querySelectorAll(".talk li")];
const shopkeeper = document.querySelector(".shopkeeper");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

document.addEventListener("pointermove", ({ clientX, clientY }) => {
  if (!play.disabled) look(clientX, clientY);
});

/** Say the example call one line at a time. The bakery talks, then looks at the caller. */
play.addEventListener("click", async () => {
  play.disabled = true;
  for (const line of lines) line.classList.add("unsaid");
  for (const line of lines) {
    await wait(450);
    line.classList.remove("unsaid");
    line.scrollIntoView({ block: "center" });
    const box = line.getBoundingClientRect();
    look(box.left, box.top + box.height / 2);
    shopkeeper.classList.toggle("talking", line.classList.contains("shop-says"));
    await wait(500 + line.textContent.length * 22);
    shopkeeper.classList.remove("talking");
  }
  play.textContent = "Play it again";
  play.disabled = false;
});
play.hidden = false;

if (location.hash === "#deleted") {
  document.getElementById("deleted").hidden = false;
  history.replaceState(null, "", "/");
}
