nextflow.enable.dsl = 2

params.sample_sheet = null
params.fastq_dir = null
params.reference = null
params.gtf = null
params.transcriptome = null
params.output_dir = "./results"
params.threads = 8
params.method = "star_salmon"  // star_salmon, star_only, salmon_only
params.singularity_cache = "/data/singularity"

include { QC_FASTQC; QC_MULTIQC } from "../modules/quality_control/qc.nf"
include { TRIM_ADAPTERS } from "../modules/quality_control/qc.nf"
include { STAR_INDEX; STAR_ALIGN } from "../modules/read_alignment/star_alignment.nf"
include { SALMON_INDEX; SALMON_QUANT; SALMON_MERGE } from "../modules/rnaseq_quant/salmon_quant.nf"
include { SAMTOOLS_INDEX_TUPLE; SAMTOOLS_STATS; SAMTOOLS_FLAGSTAT } from "../modules/utils/samtools.nf"
include { EDGER_ANALYSIS } from "../modules/differential_expression/edger_analysis.nf"

workflow {
    log.info "pipeline=${workflow.scriptName} out=${params.output_dir}"

    // Parse sample sheet: sample_name, read1, read2
    Channel
        .fromPath(params.sample_sheet)
        .splitCsv(header: true, sep: '\t')
        .map { row -> tuple(row.sample_id, file(row.read1), file(row.read2)) }
        .set { samples_ch }

    // QC
    samples_ch
        .map { sid, r1, r2 -> tuple(sid, [r1, r2]) }
        .set { fastq_ch }
    QC_FASTQC(fastq_ch)

    // Trim adapters
    // Trim adapters (paired-end; outputs are bound by name, no glob order guess)
    TRIM_ADAPTERS(samples_ch)
    trimmed_ch = TRIM_ADAPTERS.out.trimmed

    if (params.method == "star_salmon" || params.method == "star_only") {
        // STAR alignment
        STAR_INDEX(file(params.reference), file(params.gtf))
        STAR_ALIGN(trimmed_ch, STAR_INDEX.out.index)

        // BAM QC
        SAMTOOLS_STATS(STAR_ALIGN.out.bam)
        SAMTOOLS_FLAGSTAT(STAR_ALIGN.out.bam)
        SAMTOOLS_INDEX_TUPLE(STAR_ALIGN.out.bam)

        if (params.method == "star_salmon") {
            // Also run Salmon for TPM quantification
            SALMON_INDEX(file(params.transcriptome))
            SALMON_QUANT(trimmed_ch, SALMON_INDEX.out.index)
            SALMON_MERGE(SALMON_QUANT.out.quant.map { sample, quant_dir -> quant_dir }.collect())
        }
    } else if (params.method == "salmon_only") {
        // Alignment-free quantification
        SALMON_INDEX(file(params.transcriptome))
        SALMON_QUANT(trimmed_ch, SALMON_INDEX.out.index)
        SALMON_MERGE(SALMON_QUANT.out.quant.map { sample, quant_dir -> quant_dir }.collect())
    }

    // Collect QC reports
    QC_MULTIQC(QC_FASTQC.out.zip.collect())
}

