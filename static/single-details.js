/* These classic DOM adapters serve artworks from either workbench. The ES
 * module reads shared facts without applying today's workflow defaults. */
function singleDetailValue(value) {
  return typeof value === "boolean" ? (value ? "开启" : "关闭") : String(value ?? "");
}
function singleDetailRows(rows) {
  return rows.filter(([, value]) => value != null && value !== "" && typeof value !== "object").map(([label, value, key]) => {
    const content = escapeHtml(singleDetailValue(value));
    return `<div${key ? ` data-detail-value="${escapeHtml(key)}"` : ""}><dt>${escapeHtml(label)}</dt><dd${key === "model" ? ` title="${content}"` : ""}>${content}</dd></div>`;
  }).join("");
}
function mossSamplingHistoryMarkup(record) {
  const actual = record.execution_context?.moss_sampling;
  if (!Array.isArray(actual?.stages)) return "";
  const labels = { base: "底图采样", base_first: "第一段采样", base_second: "第二段采样", latent: "潜空间采样",
    post_sampler: "整图后采样", face_refine: "脸部细化", seedvr2: "SeedVR2" };
  const fields = [["seed", "实际种子"], ["start_at_step", "起始步"], ["end_at_step", "结束步"], ["steps", "总步数"],
    ["cfg", "CFG"], ["sampler_name", "采样器"], ["scheduler", "调度器"], ["denoise", "降噪幅度"],
    ["spectrum_enabled", "Spectrum"], ["add_noise", "添加噪声"], ["return_with_leftover_noise", "保留残余噪声"]];
  const section = (title, rows) => {
    const content = singleDetailRows(rows);
    return content ? `<section class="single-detail-parameter-group"><h4>${escapeHtml(title)}</h4><dl>${content}</dl></section>` : "";
  };
  const stages = actual.stages.filter(stage => stage && typeof stage === "object").map(stage =>
    section(labels[stage.stage] || stage.stage || "采样", fields.map(([key, label]) => [label, stage[key]]))).filter(Boolean);
  if (!stages.length && actual.stages.length) return "";
  const count = stages.length;
  if (actual.spectrum) stages.push(section("Spectrum 参数", Object.entries(actual.spectrum)));
  const scale = actual.dual_upscale;
  if (scale) stages.push(section("中间放大", [["倍率", scale.scale], ["算法", scale.method], ["模型格式", scale.model_format], ["半精度", scale.half_precision]]));
  return `<details class="single-detail-other" data-moss-sampling><summary>MOSS 实际采样 · ${count} 段</summary>${stages.join("")}</details>`;
}
function singleDetailOtherParameters(groups = []) {
  const content = groups.map(group => {
    const rows = singleDetailRows(group.rows);
    return rows ? `<div class="single-detail-parameter-group"><h4>${escapeHtml(group.title)}</h4><dl>${rows}</dl></div>` : "";
  }).join("");
  return content ? `<details class="single-detail-other"><summary>其他历史参数</summary>${content}</details>` : "";
}
function singleDetailReferenceMarkup(id) {
  if (typeof id !== "string" || !id) return "";
  const shortId = id.length > 16 ? `${id.slice(0, 12)}…` : id;
  return `<section class="single-detail-reference" data-single-reference><img src="/api/input-images/${escapeHtml(encodeURIComponent(id))}/image" alt="生成时保存的参考图"><div><strong>已保存参考图</strong><code title="${escapeHtml(id)}">${escapeHtml(shortId)}</code><p data-reference-status role="status" hidden>参考图不可用</p></div></section>`;
}
function singleDetailData(record) {
  const facts = artworkFacts(record, typeof config !== "undefined" ? config?.model_profiles : undefined);
  const { basic, isSingle, basePipeline, pipelinePrompt, pipelineNegative, zeroFor, positive, negative, zeroNegative } = facts;
  const settings = record.settings || {}, bound = record.bound_resources || {};
  const single = isSingle && settings.single || {}, runtime = isSingle && record.single_runtime || {};
  const mode = settings.generation_mode, dual = (isSingle ? single.dual : settings.dual) || {}, post = settings.upscalers || {};
  const variance = settings.krea_variance || single.krea_variance;
  // An unversioned snapshot may still carry independent post-process switches.
  // Read the fields that exist without asserting a version or a skipped step.
  const unversioned = settings.pipeline_version == null;
  const v4 = Number(settings.pipeline_version) >= 4 || (unversioned && post.latent?.sampler != null);
  const v3 = v4 || Number(settings.pipeline_version) >= 3 || (unversioned && [post.dlss, post.pixel_hires, post.post_sampler].some(Boolean));
  const skipShrink = !unversioned && Number(settings.pipeline_version) < 5 && post.post_sampler?.enabled;
  const dlss = v3 ? post.dlss : post.nvidia?.dlss || single.dlss;
  const stages = [];
  const face = post.face_refine || {};
  const faceText = [face.face_positive_prompt, face.face_negative_prompt, face.exclusions];
  const faceReencodes = faceText.some(value => typeof value === "string" && value.trim());
  const facePromptMode = faceReencodes ? "节点内重新编码，见下方提示词明细" : faceText.every(value => typeof value === "string") ? "使用传入条件" : undefined;
  const fields = (value, definitions) => definitions.map(([key, label]) => [label, value?.[key]]);
  const tiles = (title, value, toggle = true) => ({ title, rows: [
    ...(toggle ? [["分块处理", value?.tiled]] : []),
    ...(toggle && value?.tiled === false ? [] : fields(value, [["tile_size", "空间分块大小"], ["overlap", "空间重叠"], ["temporal_size", "时间分块大小"], ["temporal_overlap", "时间重叠"]])),
  ] });
  const sesqui = value => value?.upscale_method === "sesqui" ? [{ title: "Sesqui 潜空间模型", rows: fields(value, [["upscale_method", "放大算法"], ["model_format", "模型格式"], ["half_precision", "半精度"]]) }] : [];
  const baseGroups = [{ title: "模型与文本编码", rows: [["模型权重精度", single.weight_dtype], ["CLIP 类型", settings.clip_type]] }];
  if (variance?.enabled) baseGroups.push({ title: "Krea 变化控制", rows: fields(variance, [
    ["auto_strength_factor", "自动强度系数"], ["noise_insert", "噪声注入阶段"], ["steps_switchover_percent", "步数切换比例"],
    ["mask_starts_at", "遮罩起点"], ["mask_percent", "遮罩比例"], ["noise_distribution", "噪声分布"], ["granularity", "变化粒度"],
  ]) });
  const samplerRows = (source, second = false) => [
    ["步数", settings.steps], ["CFG", second ? source.second_cfg : settings.cfg],
    ["采样器", second ? source.second_sampler_name : settings.sampler_name],
    ["调度器", second ? source.second_scheduler : settings.scheduler],
  ];
  if (settings.base_mode === "dual_sampler") {
    stages.push({ title: "第一段采样", pipeline: dual.first_pipeline, rows: [...samplerRows(settings), ["结束步", settings.steps]], otherGroups: [...baseGroups, { title: "噪声处理", rows: [["添加噪声", dual.first_add_noise], ["保留残余噪声", dual.first_leftover_noise]] }] });
    stages.push({ title: "第二段采样", pipeline: dual.second_pipeline, rows: [...samplerRows(dual, true), ["起始步", dual.switch_step], ["结束步", settings.steps], ["中间放大", dual.scale == null ? undefined : `${dual.scale} ×`], ["放大算法", dual.upscale_method]], otherGroups: [{ title: "噪声处理", rows: [["添加噪声", dual.second_add_noise], ["保留残余噪声", dual.second_leftover_noise]] }, ...sesqui(dual), tiles("底图 VAE 解码", single.vae_decode)] });
  } else {
    stages.push({ title: "底图采样", pipeline: single.normal_pipeline, rows: [...samplerRows(settings), ["降噪幅度", mode === "img2img" ? single.denoise : settings.base_denoise]], otherGroups: [...baseGroups, ...(mode === "img2img" ? [tiles("参考图 VAE 编码", single.vae_encode)] : []), tiles("底图 VAE 解码", single.vae_decode)] });
  }
  if (v4 && post.latent?.enabled) stages.push({ title: "潜空间采样", pipeline: basePipeline, rows: [] });
  if (v3 ? post.post_sampler?.enabled : post.latent?.enabled && post.latent.second_sampler?.enabled) stages.push({ title: v3 ? "整图后采样" : "潜空间二次采样", pipeline: v3 ? basePipeline : single.latent?.pipeline, rows: [] });
  if (post.face_refine?.enabled) stages.push({ title: "脸部细化", pipeline: single.face_pipeline, rows: [] });
  for (const stage of stages) {
    if (!isSingle) stage.pipeline = "primary";
    stage.positive = pipelinePrompt(stage.pipeline);
    stage.negative = pipelineNegative(stage.pipeline); stage.zeroNegative = zeroFor(stage.pipeline);
    stage.pipelineLabel = !isSingle ? undefined : stage.pipeline === "primary" ? "主 LoRA 列表" : stage.pipeline === "secondary" ? "旧副管线 LoRA" : undefined;
  }
  const loras = (isSingle ? ["primary", "secondary"] : ["primary"]).flatMap(name => {
    const entries = name === "primary" ? settings.loras : single.loras_secondary;
    const active = Array.isArray(entries) ? entries.filter(item => item?.enabled) : [];
    const paths = name === "primary" ? bound.loras : bound.loras_secondary;
    const used = stages.filter(stage => stage.pipeline === name).map(stage => stage.title);
    // Bound paths are the load order. Only associate weights when indices match.
    if (Array.isArray(paths)) return paths.map((filename, index) => ({
      filename, strength: active.length === paths.length ? active[index].strength : undefined, stages: used.join("、"),
    })).filter(item => item.filename);
    return used.length ? active.filter(item => item.filename).map(item => ({
      filename: item.filename, strength: item.strength, stages: used.join("、"),
    })) : [];
  });
  const sampler = value => [["步数", value?.steps], ["CFG", value?.cfg], ["采样器", value?.sampler_name], ["调度器", value?.scheduler], ["降噪", value?.denoise]];
  const repairs = [
    { title: "潜空间放大", enabled: post.latent?.enabled, rows: [["倍率", post.latent?.scale_by], ["缩放方法", single.latent?.model_format ?? post.latent?.model_format], ["二次采样", post.latent?.second_sampler?.enabled], ...(post.latent?.second_sampler?.enabled ? sampler(post.latent.second_sampler) : [])], otherGroups: [...sesqui(single.latent), tiles("潜空间 VAE 编码", single.vae_encode), tiles("潜空间 VAE 解码", single.vae_decode)] },
    { title: "SeedVR2", enabled: post.seedvr2?.enabled, rows: [["模型", bound.seedvr2_model ?? post.seedvr2?.model_name], ["VAE", bound.seedvr2_vae ?? post.seedvr2?.vae_name], ["颜色匹配方法", post.seedvr2?.color_correction_method], ["倍率", post.seedvr2?.scale_by]], otherGroups: [{ title: "采样", rows: sampler(post.seedvr2?.sampler) }, { title: "模型", rows: [["模型权重精度", post.seedvr2?.weight_dtype]] }, tiles("SeedVR2 VAE 编码", post.seedvr2?.encode, false), tiles("SeedVR2 VAE 解码", post.seedvr2?.decode, false)] },
    { title: "N 卡放大", enabled: post.nvidia?.enabled, rows: [["倍率", post.nvidia?.scale], ...fields(dlss, [["style", "风格"], ["intensity", "强度"], ["local_tone", "局部光影"], ["local_struct", "局部细节"], ["output_mix", "输出混合"]])], otherGroups: [{ title: "放大与输出", rows: [["质量", post.nvidia?.quality], ["缩放方式", post.nvidia?.resize_type], ...fields(dlss, [["output_view", "输出视图"], ["gpu_gen", "显卡代际"]])] }] },
    { title: "脸部细化", enabled: face.enabled, rows: [["步数", face.steps], ["CFG", face.cfg_scale], ["采样器", face.sampler], ["调度器", face.scheduler], ["降噪", face.denoise_strength], ["提示词处理", facePromptMode], ...(faceReencodes ? [["替换正向", face.replace_positive_prompt], ["替换负向", face.replace_negative_prompt], ["排除词", face.exclusions]] : [])], otherGroups: [
      { title: "检测与裁切", rows: fields(face, [["processing_resolution", "处理分辨率"], ["face_selection", "脸部选择"], ["detection_confidence", "检测置信度"], ["manual_rotation", "手动旋转"], ["crop_padding", "裁切边距"]]) },
      { title: "预放大", rows: [["启用预放大", face.enable_pre_upscale], ...(face.enable_pre_upscale ? [["预放大模型", face.upscaler_model]] : [])] },
      { title: "蒙版与融合", rows: fields(face, [["blend_softness", "融合柔和度"], ["mask_expansion", "蒙版扩张"], ["sampling_mask_blur_size", "采样蒙版模糊大小"], ["sampling_mask_blur_strength", "采样蒙版模糊强度"]]) },
      { title: "修复选项", rows: fields(face, [["enable_color_correction", "色彩校正"], ["enable_segmentation", "图像分割"], ["enable_differential_diffusion", "差分扩散"], ["enable_lightness_rescue", "亮度修复"], ["enable_final_refinement", "最终细化"], ["offload_models_to_cpu", "模型卸载到处理器"]]) },
    ] },
  ];
  if (v3) {
    const latent = repairs.find(stage => stage.title === "潜空间放大");
    const latentConfig = isSingle ? { ...post.latent, ...single.latent } : post.latent;
    latent.rows = v4
      ? [["倍率", post.latent?.scale_by], ["缩放方法", latentConfig?.upscale_method], ...(latentConfig?.upscale_method === "sesqui" ? [["模型格式", latentConfig?.model_format]] : []), ...sampler(post.latent?.sampler), ["模型与 LoRA", "继承底图最后一段"]]
      : [["倍率", post.latent?.scale_by], ["缩放方法", single.latent?.model_format ?? post.latent?.model_format]];
    if (v4) latent.otherGroups = [...sesqui(latentConfig), tiles("潜空间 VAE 编码", single.vae_encode), tiles("潜空间 VAE 解码", single.vae_decode)];
    const nvidia = repairs.find(stage => stage.title === "N 卡放大");
    nvidia.title = "N 卡 VSR"; nvidia.rows = [["倍率", post.nvidia?.scale]]; nvidia.otherGroups = [{ title: "放大参数", rows: [["质量", post.nvidia?.quality], ["缩放方式", post.nvidia?.resize_type]] }];
    repairs.push(
      { title: "像素高清", enabled: post.pixel_hires?.enabled, rows: [["模型", bound.pixel_hires_model ?? post.pixel_hires?.model_name], ["缩图比例", skipShrink ? "后采样开启，跳过缩图" : post.pixel_hires?.percent == null ? undefined : `${post.pixel_hires.percent}%`], ["缩图算法", post.pixel_hires?.upscale_method]], otherGroups: [] },
      { title: "整图后采样", enabled: post.post_sampler?.enabled, rows: [...sampler(post.post_sampler), ["模型与 LoRA", "继承底图最后一段"]], otherGroups: [] },
      { title: "DLSS", enabled: post.dlss?.enabled, rows: fields(dlss, [["style", "风格"], ["intensity", "强度"], ["local_tone", "局部光影"], ["local_struct", "局部细节"], ["output_mix", "输出混合"]]), otherGroups: [{ title: "输出参数", rows: fields(dlss, [["output_view", "输出视图"], ["gpu_gen", "显卡代际"]]) }] },
    );
  }
  const repairOrder = v4 ? ["像素高清", "潜空间放大", "整图后采样", "脸部细化", "SeedVR2", "N 卡 VSR", "DLSS"]
    : v3 ? ["像素高清", "N 卡 VSR", "SeedVR2", "潜空间放大", "整图后采样", "脸部细化", "DLSS"] : ["潜空间放大", "SeedVR2", "N 卡放大", "脸部细化"];
  repairs.sort((a, b) => repairOrder.indexOf(a.title) - repairOrder.indexOf(b.title));
  if (variance?.enabled != null) basic.push(["Krea 变化控制", variance.enabled]);
  if (variance?.enabled) basic.push(["变化种子", record.prompt_seed], ["随机比例", variance.randomize_percent], ["变化强度", variance.strength]);
  const promptSources = [];
  for (const [key, label] of [["prefix", "原始前缀"], ["positive_prompt", "原始画面描述"], ["suffix", "原始后缀"]]) {
    if (Object.hasOwn(single, key)) promptSources.push([label, single[key]]);
  }
  if (runtime.positive !== undefined) promptSources.push(["处理后主体提示词", runtime.positive]);
  if (single.processed_prompt_override != null && single.processed_prompt_override !== runtime.positive) promptSources.push(["手动编辑的处理结果", single.processed_prompt_override]);
  for (const stage of stages) {
    const incoming = stage.title === "脸部细化" && faceReencodes;
    if (stage.positive !== undefined && (incoming || stage.positive !== positive)) promptSources.push([`${stage.title} · ${incoming ? "传入" : ""}正向`, stage.positive]);
    if (stage.negative !== undefined && (incoming || stage.negative !== negative || stage.zeroNegative !== zeroNegative)) promptSources.push([`${stage.title} · ${incoming ? "传入" : ""}负向${stage.zeroNegative ? "（条件置零）" : stage.zeroNegative === false ? "（使用文本）" : ""}`, stage.negative]);
  }
  if (face.enabled && faceReencodes) {
    promptSources.push([face.replace_positive_prompt && face.face_positive_prompt ? "脸部节点 · 替换正向文本" : "脸部节点 · 附加正向文本", face.face_positive_prompt],
      [face.replace_negative_prompt && face.face_negative_prompt ? "脸部节点 · 替换负向文本" : "脸部节点 · 附加负向文本", face.face_negative_prompt],
      ["脸部节点 · 排除词", face.exclusions], ["脸部节点处理说明", "节点按排除词、替换开关及各张脸的通配符结果重新编码。此处保留传入文本和处理设置，未记录逐张脸展开后的最终文本。"]);
  }
  const lorasKnown = stages.every(stage => stage.pipeline === "primary" ? Array.isArray(bound.loras) || Array.isArray(settings.loras)
    : stage.pipeline === "secondary" && (Array.isArray(bound.loras_secondary) || Array.isArray(single.loras_secondary)));
  return { ...facts, stages, loras, lorasKnown, repairs, promptSources: promptSources.filter(([, value]) => typeof value === "string"),
    actualSampling: mossSamplingHistoryMarkup(record) };
}
function singleDetailSummary(data) {
  const basic = new Map(data.basic);
  const mode = [basic.get("生成方式"), basic.get("底图模式")].filter(Boolean).join(" · ");
  return [
    ["来源", basic.get("来源"), "source"],
    ["模型档案", basic.get("模型档案"), "profile"],
    ["主模型", basic.get("主模型"), "model"],
    ["生成／采样", mode || undefined, "generation-sampling"],
    ["人物", basic.get("人物"), "people"],
    ["图像种子", basic.get("图像种子"), "sample-seed"],
    ["提示词种子", basic.get("提示词种子"), "prompt-seed"],
    ["底图尺寸", basic.get("底图尺寸"), "base-size"],
    ["最终图片尺寸", basic.get("最终图片尺寸"), "output-size"],
    ["负向条件", basic.get("负向条件"), "negative-mode"],
  ].filter(([, value]) => value != null);
}
function detailGroup(id, title, status, content) {
  if (!content) return "";
  return `<details class="single-detail-section" data-single-detail-group="${id}" name="single-detail-groups"><summary><span>${title}</span><small>${escapeHtml(status || "")}</small></summary><div class="single-detail-group-content">${content}</div></details>`;
}
function detailStage(title, rows, groups, status = "") {
  const values = singleDetailRows(rows), other = singleDetailOtherParameters(groups);
  if (!status && !values && !other) return "";
  return `<section class="single-detail-stage"><h3>${escapeHtml(title)}${status ? `<small>${status}</small>` : ""}</h3>${values ? `<dl>${values}</dl>` : ""}${other}</section>`;
}
function samplingGroup(data) {
  // The recorded executable graph takes precedence over configurable values.
  const stages = data.stages.filter(stage => stage.rows.length).map(stage => {
    const rows = data.actualSampling ? [] : stage.rows;
    const route = [["LoRA 来源", stage.pipelineLabel], ["负向条件", stage.zeroNegative === true ? "置零" : stage.zeroNegative === false ? "使用负面提示词" : undefined]];
    return detailStage(stage.title, [...rows, ...route], stage.otherGroups);
  }).filter(Boolean);
  const status = data.actualSampling ? "MOSS 实际采样" : stages.length ? `${stages.length} 段` : "";
  return detailGroup("sampling", "采样阶段", status, data.actualSampling + stages.join(""));
}
function repairGroup(data) {
  const repairs = data.repairs.filter(stage => typeof stage.enabled === "boolean");
  const enabled = repairs.filter(stage => stage.enabled).length;
  const summary = enabled ? `${enabled} 项启用` : "未启用";
  const rows = repairs.map(stage => stage.enabled ? detailStage(stage.title, stage.rows, stage.otherGroups, "已启用")
    : `<div class="single-detail-off"><span>${escapeHtml(stage.title)}</span><span>未启用</span></div>`).join("");
  return detailGroup("repairs", "放大与修复", summary, rows);
}
function loraGroup(data) {
  if (!data.loras.length) return data.lorasKnown ? detailGroup("loras", "实际使用的 LoRA", "未使用", "<p>未使用</p>") : "";
  const rows = data.loras.map(item => {
    const strength = item.strength == null ? "" : `<span>强度 ${escapeHtml(item.strength)}</span>`;
    return `<div class="single-detail-lora"><strong>${escapeHtml(item.filename)}</strong>${strength}<small>${escapeHtml(item.stages)}</small></div>`;
  }).join("");
  return detailGroup("loras", "实际使用的 LoRA", `${data.loras.length} 项`, rows);
}
function drawMarkup(data) {
  const body = data.motifBody ? `<details class="cast-history-body"><summary>查看使用的母题正文</summary><p>${escapeHtml(data.motifBody)}</p></details>` : "";
  const rows = data.draw.map(([label, value]) => `<span><b>${escapeHtml(label)}</b>${escapeHtml(value)}</span>`).join("");
  return body || rows ? `<div class="artwork-draw"><strong>本次实抽</strong>${rows}${body}</div>` : "";
}
function singleDetailGroups(data) {
  const basic = new Map(data.basic);
  const extra = data.basic.filter(([label]) => !["来源", "生成方式", "底图模式", "图像种子", "提示词种子", "底图尺寸", "最终图片尺寸", "参考图", "尺寸适配", "人物", "负向条件"].includes(label));
  const modelExtras = data.stages[0]?.otherGroups?.filter(item => ["模型与文本编码", "Krea 变化控制"].includes(item.title)) || [];
  const models = singleDetailRows(extra);
  const textArea = ([label, value]) => `<label>${escapeHtml(label)}<textarea rows="3" readonly>${escapeHtml(value)}</textarea></label>`;
  const sources = data.promptSources.length ? `<details class="single-detail-prompt-sources"><summary>原始输入与阶段提示词 · ${data.promptSources.length}</summary>${data.promptSources.map(textArea).join("")}</details>` : "";
  const prompts = data.positive != null || data.negative != null ? '<div data-single-prompts></div>' : "";
  const promptStatus = data.zeroNegative ? "负向条件置零" : data.positive != null && data.negative != null ? "正向 / 负向" : "";
  const reference = singleDetailReferenceMarkup(basic.get("参考图"));
  const resize = singleDetailRows([["尺寸适配", basic.get("尺寸适配")]]);
  const unused = !reference && basic.get("生成方式") === "文生图" && data.isSingle;
  const layout = data.layout?.map(area => detailStage(area.title, area.rows)).join("");
  return detailGroup("models", "模型与编码", basic.get("模型档案"), (models ? `<dl>${models}</dl>` : "") + singleDetailOtherParameters(modelExtras))
    + detailGroup("prompts", "提示词", promptStatus, prompts + sources)
    + samplingGroup(data) + loraGroup(data) + repairGroup(data)
    + detailGroup("reference", "参考图", reference ? "已保存" : unused ? "不适用" : "", reference + (resize ? `<dl>${resize}</dl>` : "") + (unused ? "<p>文生图未使用参考图</p>" : ""))
    + (layout ? detailGroup("layout", "MOSS 布局", `${data.layout.length} 区`, `<div data-detail-layout>${layout}</div>`) : "")
    + drawMarkup(data);
}
function bindSingleDetailGroups(container) {
  if (typeof StudioMotion !== "undefined") {
    StudioMotion.bindDisclosures(container);
    return;
  }
  const groups = [...container.querySelectorAll("[data-single-detail-group]")];
  for (const group of groups) group.addEventListener("toggle", () => {
    if (group.open) for (const other of groups) if (other !== group) other.open = false;
  });
}
function singleDetailLayout(single) {
  // Keep the shared prompt nodes alive while rebuilding groups or switching workbenches.
  ui.detailMain.append(ui.detailPositive.closest("label"), ui.detailNegative.closest("label"));
  ui.detailScroll.scrollTop = 0;
  ui.detailDialog.classList.toggle("is-single-detail", single);
  ui.detailDialog.classList.remove("is-regenerating");
}
function renderArtworkDetails(record) {
  let snapshot = record, profileIssue = "";
  if (typeof modelProfileDirectory !== "undefined" && modelProfileDirectory) {
    try {
      const settings = modelProfileDirectory.historySettings(record);
      snapshot = { ...record, settings, bound_resources: { ...record.bound_resources, model_profile: settings.model_profile } };
    } catch (error) {
      if (error.code !== "unknown_model_profile") throw error;
      profileIssue = error.message;
    }
  }
  const data = singleDetailData(snapshot);
  singleDetailLayout(data.isSingle);
  ui.detailStats.innerHTML = singleDetailRows(singleDetailSummary(data));
  const warning = profileIssue ? `<p role="status">${escapeHtml(profileIssue)}</p>` : "";
  ui.detailSelection.innerHTML = warning + singleDetailGroups(data)
    + (typeof loraRuntimeMarkup === "function" ? loraRuntimeMarkup(record.lora_runtime) : "")
    + (typeof resourceResolutionRecordMarkup === "function" ? resourceResolutionRecordMarkup(record) : "");
  const prompts = ui.detailSelection.querySelector("[data-single-prompts]");
  for (const [input, value, title] of [
    [ui.detailPositive, data.positive, data.isSingle ? "底图最终有效提示词" : "完整提示词"],
    [ui.detailNegative, data.negative, (data.isSingle ? "底图负面提示词" : "负面提示词") + (data.zeroNegative ? " · 编码后条件置零" : "")],
  ]) {
    const label = input.closest("label");
    input.value = value ?? "";
    label.hidden = value == null;
    label.firstChild.textContent = title;
    prompts?.append(label);
  }
  bindSingleDetailGroups(ui.detailSelection);
  const reference = ui.detailSelection.querySelector("[data-single-reference]");
  if (reference) {
    const thumbnail = reference.querySelector("img"), status = reference.querySelector("[data-reference-status]");
    const updateReference = () => {
      if (selectedRecord !== record || !reference.isConnected) return;
      const available = thumbnail.naturalWidth > 0 && thumbnail.naturalHeight > 0;
      thumbnail.hidden = !available; status.hidden = available;
      reference.classList.toggle("is-unavailable", !available);
    };
    thumbnail.onload = thumbnail.onerror = updateReference;
    if (thumbnail.complete) updateReference();
  }
  bindDetailImageSize(record);
  ui.variantButton.textContent = data.isSingle ? "同提示词变体" : "再抽变体";
  ui.reproduceImage.disabled = ui.variantButton.disabled = Boolean(profileIssue);
  singleDetailActions(data.isSingle, data.cards);
}
function bindDetailImageSize(record) {
  const image = ui.detailImage, expected = artworkLinks.image(record);
  const outputSize = ui.detailStats.querySelector('[data-detail-value="output-size"] dd');
  if (artworkLinks.isLegacyPreview(record)) {
    outputSize.textContent = "—";
    return;
  }
  if (artworkLinks.isLocalPreview(record)) {
    const { source_width: width, source_height: height } = record.preview;
    outputSize.textContent = width && height ? width + " × " + height : "原图尺寸未知";
    return;
  }
  if (!expected) outputSize.textContent = "图片不可用";
  const isCurrent = () => Boolean(expected) && selectedRecord === record && image.getAttribute("src") === expected && image.complete;
  const showSize = () => {
    if (isCurrent() && image.currentSrc === image.src && image.naturalWidth > 0 && image.naturalHeight > 0) {
      outputSize.textContent = `${image.naturalWidth} × ${image.naturalHeight}`;
    }
  };
  image.onload = showSize;
  image.onerror = () => {
    if (isCurrent() && !image.naturalWidth && (!image.currentSrc || image.currentSrc === image.src)) outputSize.textContent = "图片不可用";
  };
  showSize();
}
function singleDetailActions(single, kreaRandom = false) {
  ui.reproduceImage.textContent = kreaRandom ? "原样复现" : "复现此图";
  for (const input of ui.variantModes.querySelectorAll('input[name="regenerationMode"]')) {
    const label = input.closest("label");
    const hidden = single ? input.value !== "prompt_variant" : kreaRandom && input.value === "content_redraw";
    label.hidden = input.disabled = hidden;
    if (input.value === "prompt_variant") label.querySelector("strong").textContent = kreaRandom ? "同提示词换种子" : "同提示词变体";
    if (input.value === "settings_reroll") label.querySelector("strong").textContent = kreaRandom ? "按配置整组重抽" : "按此配置再抽";
    if (hidden && input.checked) {
      input.checked = false;
      ui.variantModes.querySelector('input[value="prompt_variant"]').checked = true;
    }
  }
  if (single || kreaRandom) ui.redrawSections.hidden = true;
  const description = ui.replayDrawer.querySelector("p");
  description.textContent = single
    ? "沿用原主模型、最终提示词与双种子，图生图使用原参考图。结果另存为新作品。"
    : "核对原主模型后沿用当时的最终提示词与双种子。硬件和节点版本等差异可能影响结果。";
}
