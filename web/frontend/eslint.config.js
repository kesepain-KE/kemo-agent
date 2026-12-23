import ts from 'typescript-eslint'
import hooks from 'eslint-plugin-react-hooks'
import globals from 'globals'

const correctness = {
  'no-dupe-else-if': 'error', 'no-dupe-keys': 'error', 'no-duplicate-case': 'error',
  'no-unreachable': 'error', 'no-unsafe-finally': 'error', 'no-async-promise-executor': 'error',
  'no-self-assign': 'error', 'no-func-assign': 'error', 'no-sparse-arrays': 'error',
  'no-unsafe-optional-chaining': 'error',
}

export default [
  {
    files: ['src/**/*.{ts,tsx}'],
    languageOptions: { parser: ts.parser },
    plugins: { 'react-hooks': hooks },
    rules: { ...correctness, 'react-hooks/rules-of-hooks': 'error', 'react-hooks/exhaustive-deps': 'warn' },
  },
  {
    files: ['src/**/*.js'],
    languageOptions: { globals: globals.browser },
    rules: { ...correctness, 'no-undef': 'error', 'no-redeclare': 'error' },
  },
]
