/* Offline enhancement only; all guide content remains readable without JavaScript. */
document.querySelectorAll('pre').forEach(function (block) {
  var button = document.createElement('button');
  button.type = 'button'; button.textContent = 'Copy';
  button.setAttribute('aria-label', 'Copy the following code or table');
  button.addEventListener('click', async function () {
    try {
      if (!navigator.clipboard) throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(block.textContent);
      button.textContent = 'Copied';
    } catch (_) {
      var selection = window.getSelection();
      var range = document.createRange(); range.selectNodeContents(block);
      selection.removeAllRanges(); selection.addRange(range);
      button.textContent = 'Selected — copy manually';
    }
  });
  block.parentNode.insertBefore(button, block);
});
