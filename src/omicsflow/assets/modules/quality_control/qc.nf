process QC_FASTQC {
    tag "FASTQC on ${sample}"
    container "singularity://qc_tools.sif"
    publishDir "${params.output_dir}", mode: 'copy'
    
    input:
    tuple val(sample), path(fastq)
    
    output:
    path "*.html", emit: html
    path "*.zip", emit: zip
    
    script:
    """
    fastqc -o . -f fastq ${fastq}
    """
}

process QC_MULTIQC {
    tag "MULTIQC"
    container "singularity://qc_tools.sif"
    publishDir "${params.output_dir}", mode: 'copy'
    
    input:
    path(input_dir)
    
    output:
    path "multiqc_report.html", emit: report
    
    script:
    """
    multiqc ${input_dir} -o . -n multiqc_report.html
    """
}

process TRIM_ADAPTERS {
    tag "TRIM on ${sample}"
    container "singularity://qc_tools.sif"

    input:
    tuple val(sample), path(read1), path(read2)

    output:
    tuple val(sample), path("${sample}_R1_val_1.fq.gz"), path("${sample}_R2_val_2.fq.gz"), emit: trimmed

    script:
    """
    cp ${read1} ${sample}_R1.fastq.gz
    cp ${read2} ${sample}_R2.fastq.gz
    trim_galore --paired -q 20 ${sample}_R1.fastq.gz ${sample}_R2.fastq.gz
    """
}
