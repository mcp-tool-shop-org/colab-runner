// @ts-check
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import tailwindcss from '@tailwindcss/vite';

/**
 * Expressive Code plugin that makes rendered `<pre>` blocks keyboard-scrollable
 * with an explicit region role and descriptive accessible label.
 * @returns {import('@astrojs/starlight/expressive-code').ExpressiveCodePlugin}
 */
function focusableCodeBlocksPlugin() {
  /** @param {any} node @param {string} label */
  function annotatePre(node, label) {
    if (!node || typeof node !== 'object') return;
    if (node.type === 'element' && node.tagName === 'pre') {
      node.properties = node.properties ?? {};
      node.properties.tabIndex = 0;
      node.properties.role = 'region';
      node.properties['aria-label'] = label;
    }
    if (Array.isArray(node.children)) {
      for (const child of node.children) {
        annotatePre(child, label);
      }
    }
  }

  return {
    name: 'focusable-code-blocks',
    hooks: {
      postprocessRenderedBlock({ codeBlock, renderData }) {
        const lang =
          codeBlock.language && codeBlock.language !== 'plaintext'
            ? codeBlock.language
            : 'text';
        const title = codeBlock.metaOptions?.getString?.('title') || '';
        const label = title ? `Code block: ${title}` : `Code block (${lang})`;
        annotatePre(renderData.blockAst, label);
      },
    },
  };
}

// https://astro.build/config
export default defineConfig({
  site: 'https://mcp-tool-shop-org.github.io',
  base: '/colab-runner',
  integrations: [
    starlight({
      title: 'Colab Runner',
      description: 'The Colab Runner handbook: running paid Google Colab windows that always stop, inside a spending cap.',
      logo: {
        src: './src/assets/logo.png',
        alt: '',
        href: '/colab-runner/',
        replacesTitle: false,
      },
      disable404Route: true,
      social: [
        { icon: 'github', label: 'GitHub', href: 'https://github.com/mcp-tool-shop-org/colab-runner' },
      ],
      sidebar: [
        {
          label: 'Handbook',
          items: [{ autogenerate: { directory: 'handbook' } }],
        },
      ],
      expressiveCode: {
        plugins: [focusableCodeBlocksPlugin()],
      },
      components: {
        Search: './src/components/Search.astro',
        MarkdownContent: './src/components/MarkdownContent.astro',
      },
      customCss: ['./src/styles/starlight-custom.css'],
    }),
  ],
  vite: {
    plugins: [tailwindcss()],
  },
});
