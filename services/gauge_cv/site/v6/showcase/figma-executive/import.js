figma.showUI(__html__, { width: 420, height: 250 });

function color(value) {
  const numbers = value.match(/[\d.]+/g) || [];
  if (value[0] === '#') {
    const n = Number.parseInt(value.slice(1), 16);
    return { r: (n >> 16) / 255, g: (n >> 8 & 255) / 255, b: (n & 255) / 255 };
  }
  return { r: Number(numbers[0]) / 255, g: Number(numbers[1]) / 255, b: Number(numbers[2]) / 255 };
}

function solid(value) { return { type: 'SOLID', color: color(value) }; }

function rect(parent, box, paint, name) {
  const node = figma.createRectangle();
  parent.appendChild(node);
  node.name = name;
  node.x = box.x;
  node.y = box.y;
  node.resize(Math.max(0.1, box.w), Math.max(0.1, box.h));
  node.fills = [paint];
  return node;
}

async function textFonts(slides) {
  const all = (await figma.listAvailableFontsAsync()).map((x) => x.fontName);
  const cache = new Map();
  for (const slide of slides) {
    for (const layer of slide.layers.filter((x) => x.kind === 'text')) {
      const key = layer.family + ':' + layer.weight;
      if (cache.has(key)) continue;
      const styles = layer.weight >= 850 ? ['Black', 'ExtraBold', 'Bold', 'Regular']
        : layer.weight >= 650 ? ['Bold', 'SemiBold', 'Regular'] : ['Regular', 'Book', 'Medium'];
      const families = [layer.family, layer.family.includes('Condensed') ? 'Roboto Condensed' : 'Inter', 'Inter'];
      let font;
      for (const family of families) {
        font = styles.map((style) => all.find((entry) => entry.family === family && entry.style === style)).find(Boolean);
        if (font) break;
      }
      if (!font) throw new Error('Не удалось подобрать шрифт для ' + layer.family);
      await figma.loadFontAsync(font);
      cache.set(key, font);
    }
  }
  return cache;
}

let importing = false;
figma.ui.onmessage = async ({ type, data }) => {
  if (type !== 'import' || importing) return;
  importing = true;
  const created = [];
  try {
    if (figma.editorType !== 'slides') throw new Error('Откройте файл Figma Slides.');
    const fonts = await textFonts(data.slides);
    const pictures = new Map(Object.entries(data.assets).map(([name, base64]) =>
      [name, figma.createImage(figma.base64Decode(base64)).hash]));
    for (const slide of data.slides) {
      const node = figma.createSlide();
      created.push(node);
      node.name = String(slide.index).padStart(2, '0') + ' ' + slide.title;
      node.fills = [solid(slide.id === 'pilot' ? '#E9E5C0' : data.paper)];
      node.setPluginData('gaugevision-speaker-notes', slide.notes);
      node.setPluginData('gaugevision-reveal', slide.reveal);
      node.setPluginData('gaugevision-transfer', slide.transfer);
      const sx = data.width / slide.width, sy = data.height / slide.height;
      for (let y = 32; y < data.height; y += 32) {
        rect(node, { x: 0, y, w: data.width, h: 1 }, solid(data.rule), 'Линовка');
      }
      for (const item of slide.layers) {
        const box = { x: item.x * sx, y: item.y * sy, w: item.w * sx, h: item.h * sy };
        if (item.kind === 'rule' || item.kind === 'shape') {
          rect(node, box, solid(item.color), item.name || 'Разделитель');
        } else if (item.kind === 'image') {
          rect(node, box, { type: 'IMAGE', imageHash: pictures.get(item.asset), scaleMode: item.fit === 'cover' ? 'FILL' : 'FIT' }, item.name);
        } else if (item.kind === 'svg') {
          const vector = figma.createNodeFromSvg(item.svg);
          node.appendChild(vector);
          vector.name = item.name;
          vector.resize(box.w, box.h);
          vector.x = box.x;
          vector.y = box.y;
        } else if (item.kind === 'text') {
          const text = figma.createText();
          node.appendChild(text);
          text.fontName = fonts.get(item.family + ':' + item.weight);
          text.characters = item.text;
          text.fontSize = item.fontSize * sx;
          text.textAutoResize = 'WIDTH_AND_HEIGHT';
          text.letterSpacing = { unit: 'PIXELS', value: (item.letterSpacing || 0) * sx };
          text.fills = [solid(item.color)];
          text.name = item.name;
          text.x = box.x;
          text.y = box.y;
        }
      }
      figma.ui.postMessage({ text: 'Создано ' + created.length + ' / ' + data.slides.length });
    }
    figma.notify('Импортировано ' + created.length + ' слайдов GaugeVision AI');
  } catch (error) {
    for (const node of created.reverse()) node.remove();
    figma.ui.postMessage({ text: String(error.message || error), error: true });
    importing = false;
  }
};
