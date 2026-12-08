/**
 * Generate a cryptographically secure client secret and populate the
 * secret field on the OAuth application admin form.
 */
(function () {
    document.addEventListener("DOMContentLoaded", function () {
        const secretField = document.getElementById("id_new_secret");
        if (!secretField) return;

        const button = document.createElement("button");
        button.type = "button";
        button.className = "button";
        button.textContent = "Generate secret";
        button.style.marginLeft = "0.5rem";

        button.addEventListener("click", function () {
            const array = new Uint8Array(32);
            crypto.getRandomValues(array);
            const secret = Array.from(array, (b) =>
                b.toString(16).padStart(2, "0")
            ).join("");
            secretField.value = secret;
            secretField.dispatchEvent(new Event("input", { bubbles: true }));
        });

        secretField.parentNode.appendChild(button);
    });
})();
