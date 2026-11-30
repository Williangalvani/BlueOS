// Tests for the compass priorities in the Vehicle Setup onboard calibration. They change the board to SITL, check that
// the page and the vehicle agree on the COMPASS_PRIOn_ID slot of each compass, then put the board and the priorities
// back. ArduPilot moves the COMPASS_DEV_ID* to follow the priorities at boot, so the compasses are read again after
// every restart.
// How to run: BLUEOS_URL=http://<ip> bun --cwd e2e e2e vehicle-setup-compass.spec.ts
import { Locator, Page } from '@playwright/test'

import {
  BACKEND_TIMEOUT, changeBoard, currentVehicle, INSTALL_TIMEOUT, installFirmware, openAutopilot, openFirmwares,
  OriginalBoard, restartAutopilot, restoreBoard, saveBoard,
} from '@/fixtures/autopilot'
import { writeParameters } from '@/fixtures/parameters'
import { closeDialog } from '@/fixtures/ui'
import { expect, preparePage, test } from '@/fixtures/vehicle'

const DEV_IDS = ['', '2', '3', '4', '5', '6', '7', '8'].map((index) => `COMPASS_DEV_ID${index}`)
const PRIORITIES = ['COMPASS_PRIO1_ID', 'COMPASS_PRIO2_ID', 'COMPASS_PRIO3_ID']
const MAVLINK = '/mavlink2rest/mavlink'
const MESSAGES = `${MAVLINK}/vehicles/1/components/1/messages`

// The COMPASS_DEV_ID* parameter of each device id, that is the data-compass-param of its checkbox, and the device id
// in each priority slot, 0 for an empty one
type Compasses = { params: Record<number, string>, priorities: number[] }

let original: OriginalBoard | undefined
let saved: Compasses | undefined

// mavlink2rest keeps the last message of each type and answers None before the first one
async function lastMessage(page: Page, name: string): Promise<{ counter: number, message?: Record<string, any> }> {
  const response = await page.request.get(`${MESSAGES}/${name}`)
  const body = await response.text()
  if (!response.ok() || body.trim() === 'None') {
    return { counter: 0 }
  }
  const { message, status } = JSON.parse(body)
  return { counter: status.time.counter, message }
}

// Device ids are too long for the parameters page, it rounds them, so they are asked to the vehicle
async function vehicleParameter(page: Page, name: string, timeout = BACKEND_TIMEOUT): Promise<number> {
  const before = (await lastMessage(page, 'PARAM_VALUE')).counter
  let value = 0
  await expect(async () => {
    const response = await page.request.post(MAVLINK, {
      data: {
        header: { system_id: 255, component_id: 240, sequence: 0 },
        message: {
          type: 'PARAM_REQUEST_READ',
          param_id: [...name.padEnd(16, '\0')],
          param_index: -1,
          target_system: 1,
          target_component: 1,
        },
      },
    })
    expect(response.ok(), `${name} should be requested`).toBeTruthy()
    const { counter, message } = await lastMessage(page, 'PARAM_VALUE')
    // Only the last PARAM_VALUE is kept, an older one or one for another parameter is not the answer
    expect(counter > before && message?.param_id.join('').replace(/\0+$/, '') === name, `${name} should be read`)
      .toBeTruthy()
    value = message!.param_value
  }).toPass({ intervals: [500], timeout })
  return value
}

async function readCompasses(page: Page): Promise<Compasses> {
  const params: Record<number, string> = {}
  for (const name of DEV_IDS) {
    // Builds with fewer compasses don't have every COMPASS_DEV_ID*
    const id = await vehicleParameter(page, name, 10_000).catch(() => 0)
    if (id) {
      params[id] = name
    }
  }
  const priorities: number[] = []
  for (const name of PRIORITIES) {
    priorities.push(await vehicleParameter(page, name))
  }
  for (const id of priorities.filter(Boolean)) {
    expect(params[id], `the priority compass ${id} should be in a COMPASS_DEV_ID*`).toBeDefined()
  }
  return { params, priorities }
}

// The priority slot of each compass in the list
function slots(compasses: Compasses): Record<number, string> {
  return Object.fromEntries(compasses.priorities.flatMap((id, slot) => (id ? [[slot, compasses.params[id]]] : [])))
}

function mask(slotList: number[]): number {
  return slotList.reduce((bits, slot) => bits | (1 << slot), 0)
}

// Vuetify puts the attributes of a v-checkbox on its input
function checkbox(dialog: Locator, param: string): Locator {
  return dialog.locator(`input[data-testid="compass-mask-checkbox"][data-compass-param="${param}"]`)
}

function disabledCheckbox(dialog: Locator, param: string): Locator {
  return dialog.locator(`input[data-testid="compass-mask-checkbox-disabled"][data-compass-param="${param}"]`)
}

// Vuetify draws its ripple over the checkbox input, so the click has to go through it once the dialog stopped moving
async function setChecked(input: Locator, checked: boolean): Promise<void> {
  await (await input.elementHandle())?.waitForElementState('stable')
  await input.setChecked(checked, { force: true })
}

async function openCalibration(page: Page): Promise<Locator> {
  await page.goto('/vehicle/setup/configure/compass')
  const panel = page.getByTestId('full-compass-calibration-panel')
  await expect(panel, 'the compass page should load').toBeVisible({ timeout: BACKEND_TIMEOUT })
  await panel.click()
  await page.getByTestId('full-compass-calibration-button').click()
  const dialog = page.getByTestId('full-compass-calibration-dialog')
  await expect(dialog, 'the onboard calibration dialog should open').toBeVisible()
  return dialog
}

// Starts the calibration and checks the compasses the vehicle calibrates, from its MAG_CAL_PROGRESS
async function expectCalibrating(page: Page, dialog: Locator, expected: number): Promise<void> {
  await expect(dialog.getByTestId('vehicle-coordinates'), 'the SITL GPS should give the coordinates')
    .toHaveText(/-?\d/, { timeout: BACKEND_TIMEOUT })
  const before = (await lastMessage(page, 'MAG_CAL_PROGRESS')).counter
  await dialog.getByTestId('full-compass-calibration-calibrate-button').click()
  await expect.poll(async () => {
    const { counter, message } = await lastMessage(page, 'MAG_CAL_PROGRESS')
    return counter > before ? message?.cal_mask : undefined
  }, {
    message: `the vehicle should calibrate the compasses in mask ${expected.toString(2)}`,
    timeout: 30_000,
  }).toBe(expected)
  await dialog.getByTestId('full-compass-calibration-cancel-button').click()
  await expect(dialog.getByTestId('full-compass-calibration-status'), 'it should cancel')
    .toContainText('Calibration cancelled', { timeout: 30_000 })
  await dialog.getByTestId('full-compass-calibration-ok-button').click()
}

async function writePriorities(page: Page, priorities: number[], restart: boolean): Promise<void> {
  await writeParameters(page, Object.fromEntries(PRIORITIES.map((name, slot) => [name, priorities[slot]])))
  if (restart) {
    await restartAutopilot(page)
  }
}

test.describe.serial('Vehicle Setup compass priorities', () => {
  test.setTimeout(300_000)

  test.beforeAll(async ({ browser }, testInfo) => {
    testInfo.setTimeout(INSTALL_TIMEOUT + BACKEND_TIMEOUT * 8)
    const page = await browser.newPage({ baseURL: testInfo.project.use.baseURL })
    await preparePage(page)
    await openAutopilot(page)
    const board = page.getByTestId('autopilot-board-name')
    const name = (await board.innerText()).trim()
    original = await saveBoard(page, name)
    if (name !== 'SITL') {
      await changeBoard(page, /SITL|Software In The Loop/)
      await expect(board, 'the board should become SITL').toHaveText(/^\s*SITL\s*$/, { timeout: BACKEND_TIMEOUT })
    }
    if (await currentVehicle(page) !== 'ArduSub') {
      const firmwares = await openFirmwares(page, 'ArduSub')
      await firmwares.getByRole('option', { name: /^STABLE-/ }).first().click()
      await installFirmware(page)
    }
    saved = await readCompasses(page)
    testInfo.annotations.push({
      type: 'original value',
      description: PRIORITIES.map((name, slot) => `${name} = ${saved!.priorities[slot]}`).join(', '),
    })
    expect(Object.keys(slots(saved)).length, 'SITL should have at least two priority compasses')
      .toBeGreaterThanOrEqual(2)
    await page.close()
  })

  test.afterAll(async ({ browser }, testInfo) => {
    if (!original) {
      return
    }
    testInfo.setTimeout(INSTALL_TIMEOUT + BACKEND_TIMEOUT * 5)
    const page = await browser.newPage({ baseURL: testInfo.project.use.baseURL })
    await preparePage(page)
    if (saved) {
      const current = await readCompasses(page)
      if (current.priorities.some((id, slot) => id !== saved!.priorities[slot])) {
        await writePriorities(page, saved.priorities, true)
      }
    }
    await openAutopilot(page)
    await restoreBoard(page, original)
    await page.close()
  })

  test('Scenario 1: the priority compasses are listed and calibrated by slot', async ({ page }) => {
    const expected = slots(saved!)
    const dialog = await openCalibration(page)
    await expect(dialog.getByTestId('compass-mask-checkbox'), 'every priority compass should be selectable')
      .toHaveCount(Object.keys(expected).length)
    for (const [slot, param] of Object.entries(expected)) {
      await expect(checkbox(dialog, param), `${param} should start selected`).toBeChecked()
      await expect(checkbox(dialog, param), `${param} should be slot ${slot}`)
        .toHaveAttribute('data-priority-slot', slot)
    }
    await expectCalibrating(page, dialog, mask(Object.keys(expected).map(Number)))
    await closeDialog(page, dialog, 'full-compass-calibration-title')
  })

  test('Scenario 2: a compass outside the priorities is listed but cannot be calibrated', async ({ page }) => {
    const expected = slots(saved!)
    // Emptying PRIO2 leaves a gap, the PRIO3 compass comes second in the list and must keep bit 2
    const emptied = Object.keys(expected).length >= 3 ? 1 : Math.max(...Object.keys(expected).map(Number))
    const removed = expected[emptied]
    const remaining = Object.keys(expected).map(Number).filter((slot) => slot !== emptied)
    // The page reads the priorities, the vehicle only uses them after a restart
    await writePriorities(page, saved!.priorities.map((id, slot) => (slot === emptied ? 0 : id)), false)
    try {
      const dialog = await openCalibration(page)
      await expect(checkbox(dialog, removed), `${removed} should not be selectable`).toHaveCount(0)
      const disabled = disabledCheckbox(dialog, removed)
      await expect(disabled, `${removed} should still be listed`).toBeAttached()
      await expect(disabled, `${removed} should be disabled`).toBeDisabled()
      for (const slot of remaining) {
        await expect(checkbox(dialog, expected[slot]), `${expected[slot]} should stay slot ${slot}`)
          .toHaveAttribute('data-priority-slot', String(slot))
      }
      // The tooltip belongs to the element around the disabled checkbox
      await disabled.locator('xpath=ancestor::div[@data-tooltip-id][1]').hover()
      await expect(
        page.locator('.v-tooltip__content').filter({ hasText: /not in the priority list and cannot be calibrated/i }),
        'the tooltip should explain how to assign a priority',
      ).toBeVisible()
      await page.mouse.move(0, 0)
      await expectCalibrating(page, dialog, mask(remaining))
      await closeDialog(page, dialog, 'full-compass-calibration-title')
    } finally {
      await writePriorities(page, saved!.priorities, false)
    }
  })

  test('Scenario 3: the calibration follows the priorities after a swap and a restart', async ({ page }) => {
    const [first, second] = saved!.priorities
    const swappedPriorities = [second, first, ...saved!.priorities.slice(2)]
    await writePriorities(page, swappedPriorities, true)
    try {
      const swapped = await readCompasses(page)
      const dialog = await openCalibration(page)
      await expect(checkbox(dialog, swapped.params[second]), 'the old PRIO2 should be slot 0')
        .toHaveAttribute('data-priority-slot', '0')
      await expect(checkbox(dialog, swapped.params[first]), 'the old PRIO1 should be slot 1')
        .toHaveAttribute('data-priority-slot', '1')
      await setChecked(checkbox(dialog, swapped.params[first]), false)
      await expect(checkbox(dialog, swapped.params[first]), 'the old PRIO1 should be unselected').not.toBeChecked()
      const others = Object.keys(slots(swapped)).map(Number).filter((slot) => slot !== 1)
      await expectCalibrating(page, dialog, mask(others))
      await closeDialog(page, dialog, 'full-compass-calibration-title')
    } finally {
      await writePriorities(page, saved!.priorities, true)
    }
  })
})
