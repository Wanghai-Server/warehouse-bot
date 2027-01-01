// mc-agent.js —— 让主账号（WHBot）真实登录游戏，帮 Python 端做三件事：
//   1. 收聊天（转给 Python 解析）
//   2. 在仓库范围里找箱子 / 潜影盒（locate）
//   3. 真的打开箱子取货 / 放货（withdraw / deposit）
// 需要：Node 18+、npm i mineflayer（可选 mineflayer-pathfinder 用于走路）
//
// 用法：node mc-agent.js --host 127.0.0.1 --port 25565 --user WHBot --version 1.21.1 --listen 8766
// 然后 config.toml 里 [bridge] mode="rcon" agent=true，[server] chat_source="agent"

const net = require('net');

function arg(name, def) {
  const i = process.argv.indexOf('--' + name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : def;
}

const HOST = arg('host', '127.0.0.1');
const PORT = parseInt(arg('port', '25565'), 10);
const USER = arg('user', 'WHBot');
const VERSION = arg('version', '1.21.1');
const LISTEN = parseInt(arg('listen', '8766'), 10);
const ANTI_AFK = arg('anti-afk', 'off') === 'on';   // 默认关闭

let mineflayer;
try {
  mineflayer = require('mineflayer');
} catch (e) {
  console.error('缺少依赖：请先执行  npm i mineflayer');
  process.exit(1);
}

let Vec3;
try { Vec3 = require('vec3').Vec3; } catch (e) { Vec3 = null; }

let bot = null;
const clients = new Set();

function log(...a) { console.log(new Date().toLocaleTimeString(), ...a); }

function broadcast(obj) {
  const line = JSON.stringify(obj) + '\n';
  for (const c of clients) { try { c.write(line); } catch (e) {} }
}

// ------------------------------ 登录 ------------------------------
function connect() {
  bot = mineflayer.createBot({
    host: HOST, port: PORT, username: USER, version: VERSION, auth: 'offline',
  });

  bot.once('spawn', () => log('已登录：', USER));
  bot.on('end', (reason) => {
    log('断线：', reason, '，10 秒后重连');
    setTimeout(connect, 10000);
  });
  bot.on('error', (e) => log('error', e.message));

  // 聊天：1.19+ 玩家消息也走 message 事件，格式是 <名字> 内容
  bot.on('message', (jsonMsg) => {
    const s = jsonMsg.toString();
    const m = /^<(.+?)> (.*)$/.exec(s);
    if (!m) return;
    if (m[1] === bot.username) return;
    broadcast({ event: 'chat', player: m[1], text: m[2] });
  });

  if (ANTI_AFK) {
    setInterval(() => {
      if (!bot || !bot.entity) return;
      try {
        bot.look(bot.entity.yaw + (Math.random() - 0.5) * 0.05, bot.entity.pitch, true);
      } catch (e) {}
    }, 60000);
  }
}

// ------------------------------ 找箱子 ------------------------------
function isContainer(block) {
  if (!block) return false;
  const n = block.name;
  return n.endsWith('chest') || n.includes('shulker_box') || n === 'barrel';
}

async function locate(min, max) {
  // 走到范围中心附近，再找附近 64 格内的容器
  const cx = (min[0] + max[0]) / 2, cy = (min[1] + max[1]) / 2, cz = (min[2] + max[2]) / 2;
  const p = bot.entity.position;
  const dist = Math.hypot(p.x - cx, p.y - cy, p.z - cz);
  if (dist > 24) {
    try {
      const { pathfinder, Movements, goals } = require('mineflayer-pathfinder');
      if (!bot.pathfinder) { bot.loadPlugin(pathfinder); bot.pathfinder.setMovements(new Movements(bot)); }
      await bot.pathfinder.goto(new goals.GoalNear(cx, cy, cz, 3));
    } catch (e) {
      log('没有 pathfinder 或走不过去：', e.message);
    }
  }
  const positions = bot.findBlocks({
    matching: isContainer,
    maxDistance: 64,
    count: 2000,
  });
  const out = [];
  for (const v of positions) {
    if (v.x < min[0] || v.x > max[0] || v.y < min[1] || v.y > max[1] || v.z < min[2] || v.z > max[2]) continue;
    const b = bot.blockAt(v);
    if (!b) continue;
    out.push([v.x, v.y, v.z, b.name.includes('shulker') ? 'shulker' : 'chest']);
  }
  return out;
}

// ------------------------------ 取货 / 放货 ------------------------------
function ensurePathfinder() {
  if (bot.pathfinder) return true;
  try {
    const { pathfinder, Movements } = require('mineflayer-pathfinder');
    bot.loadPlugin(pathfinder);
    const moves = new Movements(bot);
    moves.canDig = false;              // 不乱挖用户的方块
    moves.allow1by1towers = false;
    moves.scaffoldingBlocks = [];
    bot.pathfinder.setMovements(moves);
    return true;
  } catch (e) {
    log('没装 mineflayer-pathfinder：', e.message);
    return false;
  }
}

async function ensureNear(x, y, z, radius = 2) {
  const p = bot.entity.position;
  const d = Math.hypot(p.x - x, p.y - y, p.z - z);
  if (d <= 4) return;
  if (!ensurePathfinder()) return;
  try {
    const { goals } = require('mineflayer-pathfinder');
    await bot.pathfinder.goto(new goals.GoalNear(x, y, z, radius));
  } catch (e) {
    log('走向方块失败：', e.message);
  }
}

function itemByName(itemId) {
  const name = String(itemId).replace(/^minecraft:/, '');
  return bot.registry.itemsByName[name];
}

async function withdraw(x, y, z, itemId, count) {
  await ensureNear(x, y, z);
  await bot.lookAt(new Vec3(x + 0.5, y + 0.5, z + 0.5), true).catch(() => {});
  const block = bot.blockAt(new Vec3(x, y, z));
  if (!block) throw new Error('这里没有方块');
  const item = itemByName(itemId);
  if (!item) throw new Error('未知物品 ' + itemId);
  const cont = await bot.openContainer(block);
  try {
    const res = await cont.withdraw(item.id, null, count);
    return res ? res.count : 0;
  } finally {
    try { cont.close(); } catch (e) {}
  }
}

async function deposit(x, y, z, itemId, count) {
  await ensureNear(x, y, z);
  await bot.lookAt(new Vec3(x + 0.5, y + 0.5, z + 0.5), true).catch(() => {});
  const block = bot.blockAt(new Vec3(x, y, z));
  if (!block) throw new Error('这里没有方块');
  const item = itemByName(itemId);
  if (!item) throw new Error('未知物品 ' + itemId);
  const cont = await bot.openContainer(block);
  try {
    const res = await cont.deposit(item.id, null, count);
    return res ? res.count : 0;
  } finally {
    try { cont.close(); } catch (e) {}
  }
}

// ------------------------------ 控制口 ------------------------------
const server = net.createServer((sock) => {
  clients.add(sock);
  let buf = '';
  sock.on('data', async (chunk) => {
    buf += chunk.toString('utf-8');
    let idx;
    while ((idx = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, idx).trim();
      buf = buf.slice(idx + 1);
      if (!line) continue;
      let req;
      try { req = JSON.parse(line); } catch (e) { continue; }
      try {
        let result = null;
        if (req.cmd === 'locate') {
          result = await locate(req.min, req.max);
        } else if (req.cmd === 'withdraw') {
          result = await withdraw(req.pos[0], req.pos[1], req.pos[2], req.item, req.count);
        } else if (req.cmd === 'deposit') {
          result = await deposit(req.pos[0], req.pos[1], req.pos[2], req.item, req.count);
        } else if (req.cmd === 'pos') {
          const p = bot.entity.position;
          result = [Math.floor(p.x), Math.floor(p.y), Math.floor(p.z)];
        } else if (req.cmd === 'debug') {
          const p = bot.entity.position;
          const out = { pos: [p.x, p.y, p.z], yaw: bot.entity.yaw, pitch: bot.entity.pitch, around: {} };
          for (const [dx, dy, dz] of [[0,0,0],[1,0,0],[-1,0,0],[0,0,1],[0,0,-1],[0,-1,0],[0,1,0]]) {
            const b = bot.blockAt(p.offset(dx, dy, dz));
            out.around[`${dx},${dy},${dz}`] = b ? b.name : null;
          }
          result = out;
        } else if (req.cmd === 'players') {
          result = Object.keys(bot.players || {});
        } else if (req.cmd === 'chat') {
          bot.chat(req.text);
          result = true;
        } else {
          throw new Error('未知命令 ' + req.cmd);
        }
        sock.write(JSON.stringify({ id: req.id, ok: true, result }) + '\n');
      } catch (e) {
        sock.write(JSON.stringify({ id: req.id, ok: false, error: String(e.message || e) }) + '\n');
      }
    }
  });
  sock.on('close', () => clients.delete(sock));
  sock.on('error', () => clients.delete(sock));
});

server.listen(LISTEN, '127.0.0.1', () => log('控制口已开 127.0.0.1:' + LISTEN));
connect();
