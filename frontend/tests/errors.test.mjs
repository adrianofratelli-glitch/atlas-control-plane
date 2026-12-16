// errMsg turns any error the pages catch into a string they can render.
// FastAPI sends three shapes in `detail`; an object as a React child crashes the app (#31).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { errMsg } from '../src/errors.js'

const http = (detail, status = 422) => ({ response: { status, data: { detail } }, message: `Request failed with status code ${status}` })

test('HTTPException detail is a string and passes through', () => {
  assert.equal(errMsg(http('Cluster não encontrado.', 404)), 'Cluster não encontrado.')
})

test('pydantic validation list becomes readable text', () => {
  const pydantic = [
    { type: 'string_pattern_mismatch', loc: ['body', 'name'], msg: "String should match pattern '^[A-Za-z0-9._@-]+$'", input: 'joão silva', ctx: { pattern: '^[A-Za-z0-9._@-]+$' } },
    { type: 'value_error', loc: ['body', 'ip'], msg: 'Value error, IP ou CIDR inválido', input: '999.1.1.1/99', ctx: { error: {} } },
  ]
  const out = errMsg(http(pydantic))
  assert.equal(typeof out, 'string')
  assert.match(out, /name: String should match pattern/)
  assert.match(out, /ip: IP ou CIDR inválido/)
})

test('object detail never reaches the toast as an object', () => {
  assert.equal(typeof errMsg(http({ msg: 'campo inválido' })), 'string')
  assert.equal(errMsg(http({ msg: 'campo inválido' })), 'campo inválido')
  assert.equal(typeof errMsg(http({ foo: 1 })), 'string')
})

test('network error without response uses the message', () => {
  assert.equal(errMsg(new Error('Network Error')), 'Network Error')
  assert.equal(errMsg('boom'), 'boom')
  assert.equal(errMsg(http([])), 'Requisição inválida.')
})

test('fallback replaces the bare axios message, never a server detail', () => {
  assert.equal(errMsg(new Error('Network Error'), 'Não foi possível atualizar as métricas.'), 'Não foi possível atualizar as métricas.')
  assert.equal(errMsg(http('Admin API fora do ar', 503), 'fallback'), 'Admin API fora do ar')
})
