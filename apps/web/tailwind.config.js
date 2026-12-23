/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/*.{ts,tsx}', './src/shared/**/*.{ts,tsx}', './src/public/**/*.{ts,tsx}'],
  theme: {
    extend: {
      fontFamily: {
        sans: ['Inter', 'ui-sans-serif', 'system-ui', 'sans-serif'],
      },
    },
  },
  plugins: [],
};

