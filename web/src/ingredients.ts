import { indexIllustrations, seasoningSymbols, type illustrations } from "./seasonings";
import ingredientSheet from "./ingredient-icons.svg?no-inline";
import seasoningSheet from "./seasoning-icons.svg?no-inline";

// Names select the drawing only. Cuts, varieties, qualifiers and amounts stay in the printed text.
export const ingredientIllustrations = {
  egg: "鸡蛋 鲜鸡蛋 鲜蛋 大鸡蛋 大号鸡蛋 小鸡蛋 土鸡蛋 鸡蛋液 全蛋液 全蛋 全鸡蛋 鸡全蛋 蛋液 蛋",
  white: "蛋清 蛋白 鸡蛋清 鸡蛋白 蛋白液 鸡蛋白液 鸡蛋清液",
  yolk: "蛋黄 鸡蛋黄 鸡蛋黄液 蛋黄液 咸蛋黄 咸鸭蛋黄 熟蛋黄",
  milk: "牛奶 纯牛奶 纯奶 鲜牛奶 鲜奶 全脂牛奶 全脂奶 低脂牛奶 脱脂牛奶 冷牛奶 温牛奶",
  flour: "面粉 普通面粉 小麦面粉 小麦粉 干面粉 白面 白面粉 低筋面粉 低筋粉 低粉 中筋面粉 中筋粉 中粉 高筋面粉 高筋粉 高粉 全麦面粉 全麦粉 面包粉 面包专用粉 饺子粉 未增白中筋面粉 未增白高筋面粉 主面团中筋面粉 主面团高筋面粉 主面团用中筋面粉 主面团用高筋面粉 酵头中筋面粉 酵头高筋面粉 酵头用中筋面粉 酵头用高筋面粉",
  yeast: "酵母 干酵母 酵母粉 快速酵母粉 即发干酵母 高活性干酵母 耐高糖酵母 快速干酵母 快速酵母 即发酵母 主面团快速酵母粉 主面团用快速酵母粉 酵头快速酵母粉 酵头用快速酵母粉",
  rice: "米 大米 糯米 圆糯米 长糯米 粳米 籼米 香米 东北大米 泰国香米 大米粒",
  cornFlour: "玉米粉 玉米面 细玉米面 玉米面粉",
  riceFlour: "糯米粉 水磨糯米粉 粘米粉 大米粉",
  soybeans: "黄豆 大豆 干黄豆 泡发黄豆 泡好的黄豆",
  peas: "青豆 青豌豆 豌豆 豌豆粒 豌豆仁 青豆粒 鲜豌豆",
  cookedRice: "米饭 白米饭 隔夜米饭 剩米饭 剩饭 熟米饭 冷米饭 凉米饭 过夜米饭",
  noodles: "面条 鲜面条 水面 鲜面 手擀面 拉面 碱面条 挂面 干面条 细面条 宽面条 鸡蛋面 湿面条 熟面条 生面条",
  vermicelli: "粉丝 龙口粉丝 绿豆粉丝 细粉丝 干粉丝 泡发粉丝 粉条 红薯粉条 红苕粉条 红薯粉丝",
  tofu: "豆腐 老豆腐 北豆腐 嫩豆腐 南豆腐 内酯豆腐 水豆腐 石膏豆腐 卤水豆腐 嫩豆腐块 豆腐块 白豆腐 韧豆腐",
  peanut: "花生 花生米 花生仁 花生碎 熟花生 花生粒 生花生 生花生米 熟花生米 油炸花生米 炸花生米 炒花生米 花生米碎 去皮花生米 花生末",
  onionBulb: "洋葱 洋葱丝 洋葱块 洋葱片 洋葱丁 洋葱末 洋葱碎 紫洋葱 紫皮洋葱 红洋葱 白洋葱 黄洋葱 圆葱 干葱 红葱头 干葱头 小洋葱",
  carrot: "胡萝卜 胡萝卜丝 胡萝卜丁 胡萝卜片 胡萝卜块 胡萝卜条 胡萝卜粒 胡萝卜末 胡萝卜碎 胡罗卜 胡萝卜段",
  daikon: "白萝卜 白萝卜丝 白萝卜块 白萝卜片 白萝卜条 白萝卜丁 大白萝卜 白罗卜",
  celery: "芹菜 西芹 香芹 水芹菜 土芹菜 小芹菜 芹菜叶 芹菜段 芹菜末 芹菜碎 西芹段 芹菜丁 芹菜梗",
  greens: "青菜 小青菜 小白菜 上海青 菜心 油菜 小油菜 油菜心 青菜心 菠菜 广东菜心 青江菜 鸡毛菜",
  napa: "大白菜 白菜 白菜叶 白菜心 娃娃菜 黄芽白 黄心白菜",
  cabbage: "包菜 卷心菜 圆白菜 圆包菜 甘蓝 莲花白 牛心菜 手撕包菜 洋白菜 结球甘蓝",
  pickledGreens: "酸菜 老坛酸菜 东北酸菜 酸白菜 泡酸菜 四川酸菜 酸菜丝 酸菜叶",
  lettuce: "生菜 球生菜 玻璃生菜 生菜叶 油麦菜 罗马生菜",
  celtuce: "莴笋 青笋 莴苣笋 莴笋丝 莴笋片 莴笋条 莴笋丁 青笋片 青笋丝",
  broccoli: "西兰花 西蓝花 绿花菜 青花菜",
  garlicGreens: "青蒜 青蒜段 青蒜苗 青蒜叶 蒜苗 蒜苗段 蒜苗叶 蒜叶 大蒜苗 大蒜叶 蒜苗白 蒜苗头",
  chives: "韭菜 韭菜段 韭菜末 韭菜碎 韭菜叶 韭菜根 韭菜花",
  sprouts: "豆芽 黄豆芽 绿豆芽 银芽 豆芽菜 豆芽尖 绿豆芽菜",
  potato: "土豆 土豆片 土豆丝 土豆丁 土豆块 土豆条 小土豆 大土豆 马铃薯 洋芋 黄皮土豆 黄心土豆 红皮土豆 黑皮土豆 去皮土豆 土豆泥",
  sweetPotato: "红薯 地瓜 番薯 红苕 紫薯 山芋 红心红薯",
  shiitake: "香菇 干香菇 鲜香菇 水发香菇 泡发香菇 香菇丁 香菇片 香菇丝 香菇末 冬菇 干冬菇 花菇 干花菇",
  mushroom: "口蘑 白蘑菇 双孢菇 白口蘑 蘑菇 鲜蘑菇 蘑菇片",
  enoki: "金针菇 鲜金针菇",
  woodEar: "木耳 黑木耳 干木耳 干黑木耳 泡发木耳 泡发黑木耳 水发木耳 水发黑木耳 木耳丝 木耳碎 鲜木耳",
  cucumber: "黄瓜 青瓜 黄瓜丝 黄瓜条 黄瓜丁 黄瓜片 黄瓜段 黄瓜块 小黄瓜 鲜黄瓜",
  bitterMelon: "苦瓜 凉瓜 苦瓜片 苦瓜圈",
  winterMelon: "冬瓜 冬瓜片 冬瓜块 去皮冬瓜 白冬瓜",
  tomatoFruit: "西红柿 番茄 西红柿块 番茄块 西红柿丁 番茄丁 鲜番茄 洋柿子 小番茄 圣女果",
  greenBell: "青椒 大青椒 青甜椒 绿甜椒 绿色甜椒 绿彩椒 青柿子椒 青椒丝 青椒块 青椒丁 青椒片",
  redBell: "红椒 大红椒 红甜椒 红彩椒 红灯笼椒 红柿子椒 红椒丝 红椒块 红椒丁 红椒片",
  mixedBell: "青红椒 青红椒丝 青红椒丁 青红椒块 青、红椒 青红甜椒 青、红甜椒 青椒和红椒 彩椒 青红彩椒",
  greenChili: "青辣椒 绿辣椒 青尖椒 青线椒 青二荆条 二荆条青椒 螺丝椒 杭椒 薄皮青椒 虎皮椒 青小米辣 青小米椒 青辣椒段",
  longChili: "二荆条 二荆条辣椒 二荆条椒 二荆条段 尖椒 线椒 长辣椒 青红尖椒",
  eggplant: "茄子 紫茄子 嫩茄子 长茄子 长茄 紫皮茄子 圆茄子 圆茄 茄条 茄子条 茄子块",
  lotus: "莲藕 藕 藕片 藕丁 藕块 鲜藕 嫩藕 脆藕 老藕 莲藕片 莲藕丁",
  bamboo: "笋 冬笋 春笋 竹笋 笋片 冬笋片 笋丝 冬笋丝 笋丁 笋尖 鲜笋 罐头笋 水煮笋",
  chestnut: "马蹄 荸荠 马蹄粒 马蹄丁 马蹄碎 去皮马蹄",
  cornCob: "玉米 甜玉米 玉米粒 甜玉米粒 鲜玉米 糯玉米 玉米段 玉米棒 水果玉米",
  lemon: "柠檬 黄柠檬 鲜柠檬 柠檬片 柠檬汁 鲜柠檬汁",
  apple: "苹果 苹果块 苹果片 苹果丁",
  date: "红枣 大枣 干红枣 去核红枣 红枣片 大红枣",
  goji: "枸杞 枸杞子 红枸杞 干枸杞",
  ribs: "排骨 猪排骨 小排 猪小排 肋排 猪肋排 猪肋骨 仔排 猪仔排 肋骨 排骨段 小排骨 精排骨",
  pork: "猪肉 带皮猪肉 猪肉片 梅花肉 猪梅花肉 猪颈肉 猪后腿肉 猪前腿肉 二刀肉",
  liver: "猪肝 鲜猪肝 新鲜猪肝 猪肝片",
  trotter: "猪蹄 猪手 猪前蹄 猪前腿蹄 猪脚 猪前脚 猪后蹄 猪蹄块 猪前手",
  porkBelly: "五花肉 猪五花肉 带皮五花肉 去皮五花肉 精五花肉 五花肉片 带皮猪五花肉 五花肉块 猪五花",
  leanPork: "瘦肉 猪瘦肉 瘦猪肉 里脊 里脊肉 猪里脊 猪里脊肉 猪通脊肉 通脊肉 猪通脊 里脊肉丝 猪肉丝 肉丝 猪瘦肉丝",
  beefCut: "牛肉 牛里脊 牛里脊肉 牛肉片 牛肉丝 牛柳 肥牛 肥牛片 牛肉块 牛腩 牛腩肉 牛排 牛肋条 牛腱子 牛腱子肉 牛腱 牛腱肉 牛霖 鲜牛肉 牛上脑 牛外脊 牛肋肉 牛肋",
  lamb: "羊肉 羊腿肉 羊后腿肉 羊前腿肉 羊肉块 羊肉片 羊腿 羊后腿",
  lambRack: "羊排 羊肋排 羊排骨 羔羊排 法式羊排",
  mince: "肉馅 肉末 肉糜 猪肉末 猪肉馅 猪肉糜 五花肉馅 牛肉馅 牛肉碎 牛肉末 猪绞肉 绞肉 肉碎 瘦肉馅",
  poultry: "鸡 三黄鸡 整鸡 老鸡 老母鸡 母鸡 仔鸡 土鸡 鸡仔 小公鸡 公鸡 嫩鸡 童子鸡 走地鸡 清远鸡 文昌鸡 鲜鸡",
  drumstick: "鸡腿 鸡大腿 鸡小腿 大鸡腿 小鸡腿 琵琶腿 鸡琵琶腿 鸡全腿 鸡边腿",
  chickenMeat: "鸡肉 鸡胸肉 鸡胸 鸡脯肉 鸡脯 鸡腿肉 鸡肉丁 鸡丁 鸡腿肉丁 去骨鸡腿肉 鸡肉块 鸡胸肉丁 鸡胸肉片 鸡胸肉丝 鸡丝",
  wings: "鸡翅 鸡中翅 鸡翅中 鸡全翅 鸡翅根 翅中",
  duck: "鸭 鸭子 整鸭 老鸭 麻鸭 嫩鸭 仔鸭 水鸭 鸭肉 半片鸭",
  fish: "鱼 鲤鱼 草鱼 鲈鱼 鲫鱼 鳜鱼 花鲢 鲢鱼 黑鱼 黄鱼 大黄鱼 小黄鱼 黄花鱼 桂鱼 桂花鱼 海鲈鱼 鲳鱼 多宝鱼 鲜鱼 鲤鱼一条 鲅鱼 鲮鱼 鲶鱼 武昌鱼 胖头鱼 鲟鱼 罗非鱼 白鲢",
  fishHead: "鱼头 胖头鱼头 花鲢鱼头 鲢鱼头 大头鱼头 大鱼头",
  octopus: "八带鱼 八带 八爪鱼 章鱼 八带蛸 八带鮹 小章鱼 小八爪鱼",
  fishFillet: "鱼片 鱼肉 鱼柳 鱼肉片 草鱼片 黑鱼片 鲈鱼片 龙利鱼柳 巴沙鱼柳",
  prawn: "虾 鲜虾 大虾 活虾 海虾 基围虾 青虾 明虾 对虾 河虾 白虾 鲜大虾 大明虾 鲜活大虾 罗氏虾 黑虎虾",
  shrimp: "虾仁 鲜虾仁 大虾仁 青虾仁 鲜虾肉 虾肉 冻虾仁 鲜剥虾仁",
  driedShrimp: "虾皮 虾米 海米 干虾米 干虾仁 干虾 虾干 金钩海米",
  crab: "螃蟹 大闸蟹 河蟹 青蟹 梭子蟹 膏蟹 大肉蟹 蟹",
};

// Also used as ingredients in some recipes. Keep these aliases local to the ingredient line.
const shared = {
  ginger: "仔姜 子姜 嫩姜 姜米 姜蓉 姜块 姜段 生姜丝 生姜粒 姜丁 泡姜 泡姜片 泡仔姜",
  garlic: "蒜茸 蒜丁 蒜碎 大蒜片 大蒜末 大蒜瓣 蒜蓉末 蒜头末",
  onion: "大葱丝 大葱末 葱末 小葱花 小葱末 小葱白 葱白段 葱白丝 香葱末 香葱花 葱叶",
  scallionGinger: "葱姜段 姜葱片 姜葱段 姜片葱段",
  cilantro: "香菜杆 香菜梗段 香菜头 香菜茎",
  pickledChili: "红泡椒 泡红椒末",
  chilipepper: "红辣椒 红尖椒 红线椒 小米椒段 美人椒 红小米辣 红小米椒 小米辣椒 红辣椒丝",
  water: "室温水 常温水 凉开水 冰开水 冰凉水 纯净温水 饮用水 酵头用室温水 主面团用室温水",
  broth: "清鸡汤 鸡高汤 浓鸡汤 鲜鸡汤 骨头汤 排骨汤",
  butter: "软化无盐黄油 软化黄油 淡味黄油 融化黄油 无盐奶油 冷无盐黄油",
} satisfies Partial<Record<keyof typeof illustrations, string>>;

const ingredients = indexIllustrations(ingredientIllustrations);
const extra = indexIllustrations(shared);

/** Exact names only, apart from a trailing qualifier. No generic picture for an unknown food. */
export function ingredientIcon(raw?: string | null): string | undefined {
  if (!raw) return;
  const name = raw.trim().replace(/(?:（[^（）()]+）|\([^（）()]+\))$/, "").trim();
  const food = ingredients.get(name);
  if (food) return ingredientSheet + "#" + food;
  const common = seasoningSymbols.get(name) || extra.get(name);
  return common && seasoningSheet + "#" + common;
}
